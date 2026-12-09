"""Phase 3 RBAC, Invites, Groups, Custom Policies, Route Enforcement, and Dynamic Terminal Pod RBAC tests."""
from __future__ import annotations

import asyncio
from datetime import datetime, timedelta
import json
import os
import sys
import tempfile
import time
from types import SimpleNamespace
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

sys.path.insert(0, str(Path(__file__).resolve().parent))

from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, inspect, text

import auth
import cluster_access as ca
import cluster_explorer as explorer
import connections
from db import (
    DatabaseManager,
    OrgAccessPolicyRecord,
    OrgGroupMemberRecord,
    OrgGroupRecord,
    OrgInviteRecord,
    OrgMembershipRecord,
    OrgPolicyBindingRecord,
    OrganizationRecord,
)
import main as backend_main
import org_context
import org_portability
import rbac_policy
import resources_service
from state_manager import StateManager
import tesserak_router
import toolbox
import toolbox_connector as tc


class FakeRbacK8sAccess:
    """In-memory Kubernetes API backing ConnectorClusterAccess-like tests with EffectivePermissions."""

    mode = "connector"
    requires_ssar = False

    def __init__(
        self,
        *,
        user_email: str,
        org_id: str,
        cluster_name: str = "demo-eks",
        effective_permissions=None,
        pod_ready: bool = True,
        fail_pod_create: bool = False,
    ):
        self.user_email = user_email
        self.org_id = org_id
        self.issuer = "urn:tesserak:connector"
        self.subject = f"sub:{user_email}"
        self.account_id = "111122223333"
        self.region = "us-east-1"
        self.cluster_name = cluster_name
        self.cluster_arn = f"arn:aws:eks:us-east-1:111122223333:cluster/{cluster_name}"
        self.namespace = None
        self.endpoint = "https://demo-eks.us-east-1.eks.amazonaws.com"
        self.ca_sha256 = "0" * 64
        self.connection = SimpleNamespace(accessKey="AKIAFAKECONN")
        self.effective_permissions = effective_permissions
        self.pod_ready = pod_ready
        self.fail_pod_create = fail_pod_create
        self.calls: list[tuple[str, str, dict | None]] = []
        self.created_objects: dict[str, dict] = {}
        self.deleted_paths: list[str] = []
        self.namespaces = ["default", "staging", "dev", "kube-system"]
        self.pods = [
            {
                "apiVersion": "v1",
                "kind": "Pod",
                "metadata": {"name": "web-staging-1", "namespace": "staging", "uid": "uid-stg-1"},
                "spec": {"nodeName": "node-1", "containers": [{"name": "app"}]},
                "status": {"phase": "Running", "containerStatuses": [{"name": "app", "ready": True, "restartCount": 0}]},
            },
            {
                "apiVersion": "v1",
                "kind": "Pod",
                "metadata": {"name": "coredns-1", "namespace": "kube-system", "uid": "uid-ks-1"},
                "spec": {"nodeName": "node-1", "containers": [{"name": "coredns"}]},
                "status": {"phase": "Running", "containerStatuses": [{"name": "coredns", "ready": True, "restartCount": 0}]},
            },
            {
                "apiVersion": "v1",
                "kind": "Pod",
                "metadata": {"name": "api-dev-1", "namespace": "dev", "uid": "uid-dev-1"},
                "spec": {"nodeName": "node-1", "containers": [{"name": "api"}]},
                "status": {"phase": "Pending", "containerStatuses": [{"name": "api", "ready": False, "restartCount": 0}]},
            },
        ]

    async def eks_connection(self):
        return SimpleNamespace(tls=None, token="fake-k8s-token", expires_at=time.time() + 60)

    async def api_request(self, method: str, path: str, *, params=None, json=None, metadata_only=False, content_type="application/json", raw_body=None):
        m = method.upper()
        self.calls.append((m, path, json))

        if m == "GET" and path == "/version":
            return {"gitVersion": "v1.32.1-eks"}
        if m == "GET" and path == "/api":
            return {"versions": ["v1"]}
        if m == "GET" and path == "/apis":
            return {"groups": [{"name": "apps", "preferredVersion": {"version": "v1"}, "versions": [{"version": "v1"}]}]}
        if m == "GET" and path == "/api/v1":
            return {
                "groupVersion": "v1",
                "resources": [
                    {"name": "pods", "kind": "Pod", "namespaced": True, "verbs": ["get", "list", "watch"]},
                    {"name": "secrets", "kind": "Secret", "namespaced": True, "verbs": ["get", "list"]},
                    {"name": "events", "kind": "Event", "namespaced": True, "verbs": ["get", "list"]},
                    {"name": "nodes", "kind": "Node", "namespaced": False, "verbs": ["get", "list"]},
                    {"name": "configmaps", "kind": "ConfigMap", "namespaced": True, "verbs": ["get", "list"]},
                ],
            }
        if m == "GET" and path == "/apis/apps/v1":
            return {
                "groupVersion": "apps/v1",
                "resources": [
                    {"name": "deployments", "kind": "Deployment", "namespaced": True, "verbs": ["get", "list"]},
                ],
            }
        if m == "GET" and path == "/api/v1/namespaces":
            return {"items": [{"metadata": {"name": ns}} for ns in self.namespaces]}
        if m == "GET" and path == "/api/v1/nodes":
            return {
                "items": [
                    {
                        "metadata": {"name": "node-1", "uid": "node-uid-1", "labels": {}},
                        "spec": {"unschedulable": False},
                        "status": {
                            "capacity": {"cpu": "4", "memory": "16Gi", "pods": "110", "ephemeral-storage": "50Gi"},
                            "allocatable": {"cpu": "3800m", "memory": "15Gi", "pods": "110", "ephemeral-storage": "45Gi"},
                            "conditions": [{"type": "Ready", "status": "True"}],
                            "addresses": [{"type": "InternalIP", "address": "10.0.0.10"}],
                            "nodeInfo": {"kubeletVersion": "v1.32.1"},
                        },
                    }
                ]
            }
        if m == "GET" and path == "/api/v1/nodes/node-1":
            return (await self.api_request("GET", "/api/v1/nodes"))["items"][0]
        if m == "PATCH" and path == "/api/v1/nodes/node-1":
            return {"metadata": {"name": "node-1"}, "spec": (json or {}).get("spec", {})}
        if m == "GET" and path == "/apis/metrics.k8s.io/v1beta1/nodes":
            raise HTTPException(404, "metrics not served")
        if m == "GET" and path == "/apis/metrics.k8s.io/v1beta1/nodes/node-1":
            raise HTTPException(404, "metrics not served")
        if m == "GET" and path == "/api/v1/pods":
            return {"items": list(self.pods), "metadata": {}}
        if m == "GET" and path.startswith("/api/v1/namespaces/") and path.endswith("/pods"):
            ns = path.split("/")[4]
            return {"items": [p for p in self.pods if p["metadata"]["namespace"] == ns], "metadata": {}}
        if m == "GET" and "/pods/" in path and path.endswith("/log"):
            return "line1\nline2\n"
        if m == "GET" and "/events" in path:
            return {"items": [], "metadata": {}}
        if m == "GET" and "/namespaces/" in path and path.count("/") == 6:
            # detail get: /api/v1/namespaces/{ns}/pods/{name}
            if path in self.created_objects:
                return self.created_objects[path]
            parts = path.split("/")
            ns, res, name = parts[4], parts[5], parts[6]
            if res == "pods":
                for p in self.pods:
                    if p["metadata"]["namespace"] == ns and p["metadata"]["name"] == name:
                        return p
            raise HTTPException(404, f"{path} not found")
        if m == "GET" and path == "/api/v1/secrets":
            return {"items": [{"metadata": {"name": "db-pass", "namespace": "staging", "uid": "sec-1"}}], "metadata": {}}

        if m == "POST":
            name = ((json or {}).get("metadata") or {}).get("name", "unnamed")
            if path.endswith("/pods") and self.fail_pod_create:
                raise HTTPException(500, "Simulated pod scheduling failure")
            obj = dict(json or {})
            obj.setdefault("metadata", {})["uid"] = f"uid-{name}"
            if path.endswith("/pods"):
                obj["status"] = {
                    "phase": "Running" if self.pod_ready else "Pending",
                    "containerStatuses": [{"name": tc.CONTAINER_NAME, "ready": self.pod_ready}],
                }
            full_path = f"{path}/{name}"
            self.created_objects[full_path] = obj
            return obj

        if m == "PATCH" and path.endswith("/ephemeralcontainers"):
            return {"metadata": {"name": path.split("/")[-2]}, "spec": (json or {}).get("spec", {})}

        if m == "DELETE":
            self.deleted_paths.append(path)
            self.created_objects.pop(path, None)
            return {"status": "Success"}

        raise HTTPException(404, f"Unhandled fake path: {m} {path}")


class RbacPoliciesPhase3Tests(unittest.TestCase):
    def setUp(self):
        dev_auth_patch = patch.dict(os.environ, {"TESSERAK_ALLOW_DEV_HEADER_AUTH": "true"})
        dev_auth_patch.start()
        self.addCleanup(dev_auth_patch.stop)
        connections._ACCOUNT_CONN_CACHE.clear()
        resources_service.invalidate_resource_cache()
        backend_main.invalidate_cluster_list_cache()
        ca._FLEET_CACHE.clear()
        explorer._SUMMARY_CACHE.clear()
        explorer._CONNECTOR_KINDS_CACHE.clear()
        explorer._CONNECTOR_NODE_CACHE.clear()
        tc._OPTIONS_CACHE.clear()
        tc._ACTIVITY_TIMESTAMPS.clear()
        tc._SESSION_SNAP_CACHE.clear()
        tc._INITIALIZED_ENGINE_ID = None

    def tearDown(self):
        connections._ACCOUNT_CONN_CACHE.clear()
        resources_service.invalidate_resource_cache()
        backend_main.invalidate_cluster_list_cache()
        ca._FLEET_CACHE.clear()
        explorer._SUMMARY_CACHE.clear()
        explorer._CONNECTOR_KINDS_CACHE.clear()
        explorer._CONNECTOR_NODE_CACHE.clear()
        tc._OPTIONS_CACHE.clear()
        tc._ACTIVITY_TIMESTAMPS.clear()
        tc._SESSION_SNAP_CACHE.clear()
        tc._INITIALIZED_ENGINE_ID = None

    def _build_full_client(self, db: DatabaseManager, mgr: connections.ConnectionManager, sm: StateManager) -> TestClient:
        app = FastAPI()
        app.include_router(tesserak_router.public_router)
        app.include_router(tesserak_router.router)
        app.include_router(org_context.router)
        app.include_router(org_portability.router)
        app.include_router(rbac_policy.router)
        app.include_router(ca.router)
        app.include_router(explorer.router)
        app.include_router(toolbox.router)
        app.include_router(backend_main.app.router)
        return TestClient(app)

    def test_base_roles_custom_policies_deny_subtraction_and_fingerprinting(self):
        with tempfile.TemporaryDirectory() as tmp:
            db = DatabaseManager(f"sqlite:///{tmp}/rbac_engine.db")
            db.init_schema()
            with db.session_scope() as session:
                org = OrganizationRecord(
                    id="org-1", slug="org-1", name="Org One", account_type="organization",
                    dek_enc=db.generate_wrapped_dek(), created_by="owner@acme.io",
                )
                session.add(org)
                session.flush()
                session.add_all([
                    OrgMembershipRecord(org_id="org-1", user_email="owner@acme.io", base_role="owner"),
                    OrgMembershipRecord(org_id="org-1", user_email="admin@acme.io", base_role="admin"),
                    OrgMembershipRecord(org_id="org-1", user_email="op@acme.io", base_role="operator"),
                    OrgMembershipRecord(org_id="org-1", user_email="view@acme.io", base_role="viewer"),
                    OrgMembershipRecord(org_id="org-1", user_email="cust@acme.io", base_role="custom"),
                ])

            eff_owner = rbac_policy.resolve_effective_permissions("org-1", "owner@acme.io", db=db)
            eff_admin = rbac_policy.resolve_effective_permissions("org-1", "admin@acme.io", db=db)
            eff_op = rbac_policy.resolve_effective_permissions("org-1", "op@acme.io", db=db)
            eff_view = rbac_policy.resolve_effective_permissions("org-1", "view@acme.io", db=db)
            eff_cust = rbac_policy.resolve_effective_permissions("org-1", "cust@acme.io", db=db)

            # Platform scopes by role
            self.assertTrue(rbac_policy.can_platform_permission(eff_owner, "org:delete"))
            self.assertTrue(rbac_policy.can_platform_permission(eff_owner, "org:export"))
            self.assertFalse(rbac_policy.can_platform_permission(eff_admin, "org:delete"))
            self.assertFalse(rbac_policy.can_platform_permission(eff_admin, "org:export"))
            self.assertTrue(rbac_policy.can_platform_permission(eff_admin, "members:manage"))
            self.assertTrue(rbac_policy.can_platform_permission(eff_admin, "policies:manage"))
            self.assertTrue(rbac_policy.can_platform_permission(eff_op, "clusters:sync"))
            self.assertTrue(rbac_policy.can_platform_permission(eff_op, "pipelines:trigger"))
            self.assertFalse(rbac_policy.can_platform_permission(eff_op, "guardrails:write"))
            self.assertTrue(rbac_policy.can_platform_permission(eff_view, "clusters:read"))
            self.assertFalse(rbac_policy.can_platform_permission(eff_view, "resources:write"))
            self.assertFalse(rbac_policy.can_platform_permission(eff_cust, "clusters:read"))

            # K8s actions by role
            self.assertTrue(eff_owner.is_cluster_admin)
            self.assertTrue(eff_admin.is_cluster_admin)
            self.assertFalse(eff_op.is_cluster_admin)
            self.assertTrue(rbac_policy.can_k8s_permission(eff_op, "prod", "default", "pods", "exec"))
            self.assertFalse(rbac_policy.can_k8s_permission(eff_op, "prod", "default", "pods", "admin"))
            self.assertTrue(rbac_policy.can_k8s_permission(eff_view, "prod", "default", "pods", "view"))
            self.assertTrue(rbac_policy.can_k8s_permission(eff_view, "prod", "default", "pods/log", "logs"))
            self.assertFalse(rbac_policy.can_k8s_permission(eff_view, "prod", "default", "pods", "exec"))
            self.assertFalse(rbac_policy.can_k8s_permission(eff_cust, "prod", "default", "pods", "view"))

            # Bind group + custom allow + explicit deny policy
            with db.session_scope() as session:
                grp = OrgGroupRecord(id="grp-stg", org_id="org-1", name="staging-devs")
                session.add(grp)
                session.flush()
                session.add(OrgGroupMemberRecord(group_id="grp-stg", user_email="cust@acme.io"))
                pol_allow = OrgAccessPolicyRecord(
                    id="pol-stg", org_id="org-1", name="stg-pods",
                    rules_json=[{
                        "effect": "allow",
                        "clusters": ["prod"],
                        "namespaces": ["staging"],
                        "k8sResources": ["pods"],
                        "actions": ["view", "logs", "exec"],
                        "platformScopes": ["clusters:read"],
                    }],
                )
                pol_deny = OrgAccessPolicyRecord(
                    id="pol-no-sec", org_id="org-1", name="no-secrets-no-ks",
                    rules_json=[
                        {"effect": "deny", "clusters": ["*"], "namespaces": ["*"], "k8sResources": ["secrets"], "actions": ["*"], "platformScopes": []},
                        {"effect": "deny", "clusters": ["*"], "namespaces": ["kube-system"], "k8sResources": ["*"], "actions": ["*"], "platformScopes": []},
                    ],
                )
                session.add_all([pol_allow, pol_deny])
                session.flush()
                session.add(OrgPolicyBindingRecord(id="b1", org_id="org-1", policy_id="pol-stg", subject_type="group", subject_id="grp-stg"))
                session.add(OrgPolicyBindingRecord(id="b2", org_id="org-1", policy_id="pol-no-sec", subject_type="user", subject_id="op@acme.io"))

            eff_cust2 = rbac_policy.resolve_effective_permissions("org-1", "cust@acme.io", db=db)
            self.assertNotEqual(eff_cust.policy_fingerprint, eff_cust2.policy_fingerprint)
            self.assertTrue(rbac_policy.can_k8s_permission(eff_cust2, "prod", "staging", "pods", "exec"))
            self.assertFalse(rbac_policy.can_k8s_permission(eff_cust2, "prod", "default", "pods", "view"))
            self.assertFalse(rbac_policy.can_k8s_permission(eff_cust2, "dev-cluster", "staging", "pods", "view"))
            self.assertFalse(rbac_policy.can_k8s_permission(eff_cust2, "prod", "staging", "secrets", "view"))
            with self.assertRaises(HTTPException) as ctx:
                rbac_policy.require_k8s_permission(eff_cust2, "prod", "kube-system", "pods", "view")
            self.assertEqual(ctx.exception.status_code, 403)

            # Deny subtraction compilation
            eff_op2 = rbac_policy.resolve_effective_permissions("org-1", "op@acme.io", db=db)
            compiled = rbac_policy.compile_k8s_rbac_rules(eff_op2, "prod", known_namespaces=["default", "kube-system", "apps"])
            self.assertFalse(compiled["isClusterAdmin"])
            self.assertFalse(compiled["clusterWide"])
            self.assertEqual(sorted(compiled["namespaces"].keys()), ["apps", "default"])
            default_res = {r for pr in compiled["namespaces"]["default"] for r in pr["resources"]}
            self.assertNotIn("secrets", default_res)
            self.assertNotIn("*", default_res)
            self.assertIn("pods/log", default_res)
            self.assertIn("pods/exec", default_res)
            self.assertIn("pods/ephemeralcontainers", default_res)
            api_groups = {g for pr in compiled["namespaces"]["default"] for g in pr["apiGroups"]}
            self.assertIn("", api_groups)
            self.assertIn("apps", api_groups)
            self.assertIn("batch", api_groups)
            self.assertIn("networking.k8s.io", api_groups)

            # _caller_scope includes policy_fingerprint and isolates cache keys across policy changes
            acc1 = SimpleNamespace(subject="sub1", org_id="org-1", connection=SimpleNamespace(accessKey="AKIA1"), effective_permissions=eff_cust)
            acc2 = SimpleNamespace(subject="sub1", org_id="org-1", connection=SimpleNamespace(accessKey="AKIA1"), effective_permissions=eff_cust2)
            self.assertNotEqual(explorer._caller_scope(acc1), explorer._caller_scope(acc2))
            self.assertTrue(explorer._caller_scope(acc2).endswith(eff_cust2.policy_fingerprint))
            db.engine.dispose()

    def test_invites_sole_owner_guard_groups_policies_and_portability_e2e(self):
        with tempfile.TemporaryDirectory() as tmp:
            src_db = DatabaseManager(f"sqlite:///{tmp}/src.db")
            dst_db = DatabaseManager(f"sqlite:///{tmp}/dst.db")
            src_db.init_schema()
            dst_db.init_schema()

            with patch.dict(os.environ, {"TESSERAK_SESSION_SECRET": "src-master-secret-111"}, clear=False):
                mgr = connections.ConnectionManager(db=src_db)
                sm = StateManager(db=src_db)
                client = self._build_full_client(src_db, mgr, sm)

                with patch.object(org_context, "get_db", return_value=src_db), \
                     patch.object(org_portability, "get_db", return_value=src_db), \
                     patch.object(rbac_policy, "get_db", return_value=src_db), \
                     patch.object(tesserak_router, "get_db", return_value=src_db), \
                     patch.object(backend_main, "get_db", return_value=src_db), \
                     patch.object(auth, "_require_auth_dependency", None):

                    # Owner creates personal + team org
                    client.get("/api/orgs", headers={"X-User-Email": "owner@acme.io"})
                    org_res = client.post(
                        "/api/orgs",
                        headers={"X-User-Email": "owner@acme.io"},
                        json={"name": "Platform Org", "slug": "platform-org", "accountType": "organization"},
                    )
                    self.assertEqual(org_res.status_code, 201)
                    org_id = org_res.json()["id"]

                    # Sole owner demote / delete blocked (400)
                    self.assertEqual(
                        client.patch(
                            f"/api/orgs/{org_id}/members/owner@acme.io",
                            headers={"X-User-Email": "owner@acme.io"},
                            json={"baseRole": "viewer"},
                        ).status_code,
                        400,
                    )
                    self.assertEqual(
                        client.delete(
                            f"/api/orgs/{org_id}/members/owner@acme.io",
                            headers={"X-User-Email": "owner@acme.io"},
                        ).status_code,
                        400,
                    )

                    # Create group + policy + binding
                    grp = client.post(
                        f"/api/orgs/{org_id}/groups",
                        headers={"X-User-Email": "owner@acme.io"},
                        json={"name": "sre-team", "description": "SRE"},
                    ).json()
                    pol = client.post(
                        f"/api/orgs/{org_id}/policies",
                        headers={"X-User-Email": "owner@acme.io"},
                        json={
                            "name": "sre-policy",
                            "rules": [{
                                "effect": "allow",
                                "clusters": ["*"],
                                "namespaces": ["staging"],
                                "k8sResources": ["pods"],
                                "actions": ["view", "logs", "exec"],
                                "platformScopes": ["clusters:read"],
                            }],
                        },
                    ).json()
                    client.post(
                        f"/api/orgs/{org_id}/policy-bindings",
                        headers={"X-User-Email": "owner@acme.io"},
                        json={"policyId": pol["id"], "subjectType": "group", "subjectId": grp["id"]},
                    )

                    # Invite SRE user with group
                    inv_payload = client.post(
                        f"/api/orgs/{org_id}/invites",
                        headers={"X-User-Email": "owner@acme.io"},
                        json={"email": "sre@acme.io", "baseRole": "custom", "groupIds": [grp["id"]]},
                    ).json()
                    token = inv_payload["token"]
                    self.assertEqual(len(client.get("/api/orgs/invites/pending", headers={"X-User-Email": "sre@acme.io"}).json()["invites"]), 1)
                    # Wrong caller email -> 403
                    self.assertEqual(
                        client.post("/api/orgs/invites/accept", headers={"X-User-Email": "other@acme.io"}, json={"token": token}).status_code,
                        403,
                    )
                    # Accept -> 200, repeat -> 409
                    self.assertEqual(
                        client.post("/api/orgs/invites/accept", headers={"X-User-Email": "sre@acme.io"}, json={"token": token}).status_code,
                        200,
                    )
                    self.assertEqual(
                        client.post("/api/orgs/invites/accept", headers={"X-User-Email": "sre@acme.io"}, json={"token": token}).status_code,
                        409,
                    )

                    # Export bundle including groups/policies/bindings
                    exp_res = client.post(
                        f"/api/orgs/{org_id}/export",
                        headers={"X-User-Email": "owner@acme.io"},
                        json={"includeSecrets": True, "passphrase": "backup-password-123"},
                    )
                    self.assertEqual(exp_res.status_code, 200)
                    bundle = exp_res.json()
                    self.assertEqual(len(bundle["data"]["groups"]), 1)
                    self.assertEqual(len(bundle["data"]["policies"]), 1)
                    self.assertEqual(len(bundle["data"]["policyBindings"]), 1)

            with patch.dict(os.environ, {"TESSERAK_SESSION_SECRET": "dst-master-secret-999"}, clear=False):
                imp = org_portability.import_org_bundle(
                    bundle,
                    passphrase="backup-password-123",
                    owner_email="newowner@dst.io",
                    db=dst_db,
                )
                new_org_id = imp["organization"]["id"]
                self.assertEqual(imp["importedCounts"]["groups"], 1)
                self.assertEqual(imp["importedCounts"]["policies"], 1)
                self.assertEqual(imp["importedCounts"]["policyBindings"], 1)

                eff_sre_dst = rbac_policy.resolve_effective_permissions(new_org_id, "sre@acme.io", db=dst_db)
                self.assertEqual(eff_sre_dst.group_names, ["sre-team"])
                self.assertTrue(rbac_policy.can_k8s_permission(eff_sre_dst, "any", "staging", "pods", "exec"))
                self.assertFalse(rbac_policy.can_k8s_permission(eff_sre_dst, "any", "kube-system", "pods", "view"))

            src_db.engine.dispose()
            dst_db.engine.dispose()

    def test_explorer_and_platform_route_enforcement(self):
        with tempfile.TemporaryDirectory() as tmp:
            db = DatabaseManager(f"sqlite:///{tmp}/routes.db")
            db.init_schema()
            mgr = connections.ConnectionManager(db=db)
            sm = StateManager(db=db)
            client = self._build_full_client(db, mgr, sm)

            with patch.object(org_context, "get_db", return_value=db), \
                 patch.object(rbac_policy, "get_db", return_value=db), \
                 patch.object(tesserak_router, "get_db", return_value=db), \
                 patch.object(tesserak_router, "connection_manager", mgr), \
                 patch.object(backend_main, "get_db", return_value=db), \
                 patch.object(backend_main, "connection_manager", mgr), \
                 patch.object(backend_main, "state_manager", sm), \
                 patch.object(ca, "get_db", return_value=db), \
                 patch.object(explorer, "get_db", return_value=db), \
                 patch.object(auth, "_require_auth_dependency", None):

                with db.session_scope() as session:
                    session.add(OrganizationRecord(
                        id="org-r", slug="org-r", name="Org Routes", account_type="organization",
                        dek_enc=db.generate_wrapped_dek(), created_by="owner@r.io",
                    ))
                    session.flush()
                    session.add_all([
                        OrgMembershipRecord(org_id="org-r", user_email="owner@r.io", base_role="owner"),
                        OrgMembershipRecord(org_id="org-r", user_email="admin@r.io", base_role="admin"),
                        OrgMembershipRecord(org_id="org-r", user_email="op@r.io", base_role="operator"),
                        OrgMembershipRecord(org_id="org-r", user_email="view@r.io", base_role="viewer"),
                        OrgMembershipRecord(org_id="org-r", user_email="stg@r.io", base_role="custom"),
                    ])
                    pol = OrgAccessPolicyRecord(
                        id="pol-stg-only", org_id="org-r", name="stg-only",
                        rules_json=[{
                            "effect": "allow",
                            "clusters": ["demo-eks"],
                            "namespaces": ["staging"],
                            "k8sResources": ["pods", "events"],
                            "actions": ["view", "logs", "exec"],
                            "platformScopes": ["clusters:read"],
                        }],
                    )
                    session.add(pol)
                    session.flush()
                    session.add(OrgPolicyBindingRecord(
                        id="b-stg", org_id="org-r", policy_id="pol-stg-only", subject_type="user", subject_id="stg@r.io",
                    ))

                # 1. Platform route enforcement matrix
                # Viewer blocked on write endpoints
                v_hdr = {"X-User-Email": "view@r.io", "X-Org-Id": "org-r"}
                for method, path, body in (
                    ("POST", "/api/integrations", {"name": "GH", "provider": "github", "category": "scm", "secret": "tok"}),
                    ("POST", "/api/guardrails/rules", {"name": "R", "description": "D", "category": "Security", "severity": "warn"}),
                    ("POST", "/api/approvals/apr-1/decision", {"decision": "approve"}),
                    ("POST", "/api/resources", {"name": "b1", "serviceType": "S3 Bucket", "region": "us-east-1", "environment": "staging"}),
                    ("POST", "/api/pipelines", {"name": "p1", "repositoryUrl": "https://github.com/a/b.git", "targetCluster": "eks:c"}),
                    ("POST", "/api/pipelines/pip-1/trigger", {}),
                    ("POST", "/api/connections", {"accountName": "Acct1", "accessKey": "AKIA1", "secretKey": "SEC1", "region": "us-east-1"}),
                    ("POST", "/clusters", {"name": "c1", "region": "us-east-1", "accountId": "111122223333"}),
                    ("POST", "/clusters/c1/sync", {}),
                    ("POST", "/clusters/c1/nodegroups", {"nodegroupName": "ng1"}),
                    ("POST", "/clusters/c1/community-addons", {"addonId": "metrics-server"}),
                    ("DELETE", "/clusters/c1/pods/default/pod-1", None),
                ):
                    r = client.request(method, path, headers=v_hdr, json=body)
                    self.assertEqual(r.status_code, 403, msg=f"Expected 403 for viewer {method} {path}, got {r.status_code}: {r.text}")

                # Viewer allowed on read endpoints
                self.assertEqual(client.get("/api/guardrails", headers=v_hdr).status_code, 200)
                self.assertEqual(client.get("/api/pipelines", headers=v_hdr).status_code, 200)

                # Operator blocked on guardrails:write, approvals:decide, clusters:write, allowed on clusters:sync (fails on missing AWS conn 400, not 403)
                op_hdr = {"X-User-Email": "op@r.io", "X-Org-Id": "org-r"}
                self.assertEqual(client.post("/api/guardrails/rules", headers=op_hdr, json={"name": "R", "description": "D", "category": "Security", "severity": "warn"}).status_code, 403)
                self.assertEqual(client.post("/api/approvals/apr-1/decision", headers=op_hdr, json={"decision": "approve"}).status_code, 403)
                self.assertEqual(client.post("/clusters", headers=op_hdr, json={"name": "c1", "region": "us-east-1", "accountId": "111122223333"}).status_code, 403)
                self.assertNotEqual(client.post("/clusters/c1/sync", headers=op_hdr).status_code, 403)

                # Admin allowed on guardrails:write, blocked on org delete/export
                adm_hdr = {"X-User-Email": "admin@r.io", "X-Org-Id": "org-r"}
                self.assertEqual(client.post("/api/guardrails/rules", headers=adm_hdr, json={"name": "R2", "description": "D", "category": "Security", "severity": "warn"}).status_code, 200)
                self.assertEqual(client.delete("/api/orgs/org-r", headers=adm_hdr).status_code, 403)

                # 2. Explorer route enforcement with FakeRbacK8sAccess
                eff_stg = rbac_policy.resolve_effective_permissions("org-r", "stg@r.io", db=db)
                eff_view = rbac_policy.resolve_effective_permissions("org-r", "view@r.io", db=db)
                fake_access = FakeRbacK8sAccess(user_email="stg@r.io", org_id="org-r", cluster_name="demo-eks", effective_permissions=eff_stg)

                client.app.dependency_overrides[explorer.get_cluster_access] = lambda: fake_access
                base = "/api/kubernetes/111122223333/us-east-1/demo-eks"

                # Summary: omits nodes/metrics and counts only staging pods (1 pod)
                summ = client.get(f"{base}/summary")
                self.assertEqual(summ.status_code, 200)
                self.assertIsNone(summ.json()["nodes"])
                self.assertEqual(summ.json()["pods"]["total"], 1)

                # Kinds: omits cluster-scoped nodes & disallowed secrets; denied namespace -> 403
                kinds_ok = client.get(f"{base}/kinds?namespace=staging")
                self.assertEqual(kinds_ok.status_code, 200)
                kind_names = {k["resource"] for k in kinds_ok.json()["items"]}
                self.assertEqual(kind_names, {"pods", "events"})
                self.assertEqual(client.get(f"{base}/kinds?namespace=kube-system").status_code, 403)

                # Resources: unfiltered pods filters to staging only; kube-system -> 403; cluster-scoped nodes -> 403; secrets -> 403
                pods_all = client.get(f"{base}/resources/core/v1/pods")
                self.assertEqual(pods_all.status_code, 200)
                self.assertEqual([p["namespace"] for p in pods_all.json()["items"]], ["staging"])
                self.assertEqual(client.get(f"{base}/resources/core/v1/pods?namespace=kube-system").status_code, 403)
                self.assertEqual(client.get(f"{base}/resources/core/v1/nodes").status_code, 403)
                self.assertEqual(client.get(f"{base}/resources/core/v1/secrets?namespace=staging").status_code, 403)

                # Logs / Exec / Ephemeral / Apply / Delete / Node detail / Cordon
                self.assertEqual(client.get(f"{base}/logs?namespace=staging&pod=web-staging-1&container=app").status_code, 200)
                self.assertEqual(client.get(f"{base}/logs?namespace=kube-system&pod=coredns-1&container=coredns").status_code, 403)
                self.assertEqual(client.post(f"{base}/pods/staging/web-staging-1/exec-ticket").status_code, 200)
                self.assertEqual(client.post(f"{base}/pods/kube-system/coredns-1/exec-ticket").status_code, 403)
                self.assertEqual(client.post(f"{base}/pods/staging/web-staging-1/ephemeral-containers", json={"image": "busybox:latest"}).status_code, 403)
                self.assertEqual(client.post(f"{base}/resources/apply", json={"yaml": "apiVersion: v1\nkind: Pod\nmetadata:\n  name: p1\n  namespace: staging\n"}).status_code, 403)
                self.assertEqual(client.delete(f"{base}/resources/core/v1/pods/web-staging-1?namespace=staging").status_code, 403)
                self.assertEqual(client.get(f"{base}/nodes/node-1/detail").status_code, 403)
                self.assertEqual(client.patch(f"{base}/nodes/node-1/cordon", json={"unschedulable": True}).status_code, 403)

                # Switch to viewer: cannot exec-ticket, can view node detail, cannot cordon
                fake_access.user_email = "view@r.io"
                fake_access.effective_permissions = eff_view
                self.assertEqual(client.post(f"{base}/pods/staging/web-staging-1/exec-ticket").status_code, 403)
                self.assertEqual(client.get(f"{base}/nodes/node-1/detail").status_code, 200)
                self.assertEqual(client.patch(f"{base}/nodes/node-1/cordon", json={"unschedulable": True}).status_code, 403)

                # Fleet summary filters out clusters disallowed for stg@r.io
                fleet_clusters = [
                    {"accountId": "111122223333", "region": "us-east-1", "name": "demo-eks", "accessMode": "admin", "namespace": None, "status": "ACTIVE", "version": "v1.32"},
                    {"accountId": "111122223333", "region": "us-east-1", "name": "prod-eks", "accessMode": "admin", "namespace": None, "status": "ACTIVE", "version": "v1.32"},
                ]
                fake_access.effective_permissions = eff_stg
                with patch.object(ca, "_connector_identity", AsyncMock(return_value=("stg@r.io", int(time.time()) + 3600, "urn:tesserak:connector"))), \
                     patch.object(ca, "_resolve_connector_org_id", AsyncMock(return_value="org-r")), \
                     patch.object(ca, "_list_connector_clusters", AsyncMock(return_value=fleet_clusters)), \
                     patch.object(explorer, "build_connector_cluster_access", AsyncMock(return_value=fake_access)):
                    fl = client.get("/api/kubernetes/fleet-summary")
                    self.assertEqual(fl.status_code, 200)
                    self.assertEqual([c["name"] for c in fl.json()["clusters"]], ["demo-eks"])

            db.engine.dispose()

    def test_dynamic_terminal_pod_rbac_synthesis_failure_and_idle_cleanup(self):
        with tempfile.TemporaryDirectory() as tmp:
            db = DatabaseManager(f"sqlite:///{tmp}/term_rbac.db")
            db.init_schema()
            with db.session_scope() as session:
                session.add(OrganizationRecord(
                    id="org-t", slug="org-t", name="Term Org", account_type="organization",
                    dek_enc=db.generate_wrapped_dek(), created_by="owner@t.io",
                ))
                session.flush()
                session.add_all([
                    OrgMembershipRecord(org_id="org-t", user_email="owner@t.io", base_role="owner"),
                    OrgMembershipRecord(org_id="org-t", user_email="op@t.io", base_role="operator"),
                    OrgMembershipRecord(org_id="org-t", user_email="view@t.io", base_role="viewer"),
                    OrgMembershipRecord(org_id="org-t", user_email="stg@t.io", base_role="custom"),
                ])
                pol_op_deny = OrgAccessPolicyRecord(
                    id="pol-op-deny", org_id="org-t", name="deny-sec",
                    rules_json=[{"effect": "deny", "clusters": ["*"], "namespaces": ["*"], "k8sResources": ["secrets"], "actions": ["*"], "platformScopes": []}],
                )
                pol_stg = OrgAccessPolicyRecord(
                    id="pol-stg", org_id="org-t", name="stg-only",
                    rules_json=[{
                        "effect": "allow", "clusters": ["*"], "namespaces": ["staging", "dev"],
                        "k8sResources": ["pods", "deployments"], "actions": ["view", "logs", "exec"], "platformScopes": [],
                    }],
                )
                session.add_all([pol_op_deny, pol_stg])
                session.flush()
                session.add_all([
                    OrgPolicyBindingRecord(id="b-op", org_id="org-t", policy_id="pol-op-deny", subject_type="user", subject_id="op@t.io"),
                    OrgPolicyBindingRecord(id="b-stg", org_id="org-t", policy_id="pol-stg", subject_type="user", subject_id="stg@t.io"),
                ])

            app = FastAPI()
            app.include_router(toolbox.router)
            client = TestClient(app, base_url="https://terminal.example.org")

            base = "/api/kubernetes/111122223333/us-east-1/demo-eks"

            with patch.object(tc, "get_db", return_value=db), \
                 patch.object(toolbox, "require_stream_transport", return_value=None):

                # Ensure _ensure_tables adds rbac_resources_json cleanly
                tc._ensure_tables()
                cols = {c["name"] for c in inspect(db.engine).get_columns("connector_terminal_sessions")}
                self.assertIn("rbac_resources_json", cols)

                # 1. Viewer blocked (403)
                eff_view = rbac_policy.resolve_effective_permissions("org-t", "view@t.io", db=db)
                acc_view = FakeRbacK8sAccess(user_email="view@t.io", org_id="org-t", effective_permissions=eff_view)
                app.dependency_overrides[toolbox.get_cluster_access] = lambda: acc_view
                self.assertEqual(
                    client.post(f"{base}/terminal/sessions", json={"preset": "ubuntu", "namespace": "default"}).status_code,
                    403,
                )

                # 2. Operator with deny-secrets: rejected if accessLevel="admin", succeeds with scoped ClusterRole when read/omitted
                eff_op = rbac_policy.resolve_effective_permissions("org-t", "op@t.io", db=db)
                acc_op = FakeRbacK8sAccess(user_email="op@t.io", org_id="org-t", effective_permissions=eff_op)
                app.dependency_overrides[toolbox.get_cluster_access] = lambda: acc_op
                self.assertEqual(
                    client.post(f"{base}/terminal/sessions", json={"preset": "ubuntu", "namespace": "default", "accessLevel": "admin"}).status_code,
                    403,
                )
                s_op = client.post(f"{base}/terminal/sessions", json={"preset": "ubuntu", "namespace": "default"})
                self.assertEqual(s_op.status_code, 200)
                sid_op = s_op.json()["id"]
                # Scoped ClusterRole created without secrets or "*"
                cr_objs = [v for k, v in acc_op.created_objects.items() if v.get("kind") == "ClusterRole"]
                self.assertEqual(len(cr_objs), 1)
                cr_res = {r for pr in cr_objs[0]["rules"] for r in pr["resources"]}
                self.assertNotIn("secrets", cr_res)
                self.assertNotIn("*", cr_res)
                self.assertEqual(cr_objs[0]["metadata"]["labels"]["tesserak.io/session"], sid_op)

                # End session cleans up Pod, SA, ClusterRole, ClusterRoleBinding
                self.assertEqual(client.delete(f"{base}/terminal/sessions/{sid_op}").status_code, 200)
                self.assertEqual(acc_op.created_objects, {})

                # 3. Namespace-scoped user (staging, dev): denied in kube-system (403); succeeds in staging with Role + RoleBinding per allowed ns
                eff_stg = rbac_policy.resolve_effective_permissions("org-t", "stg@t.io", db=db)
                acc_stg = FakeRbacK8sAccess(user_email="stg@t.io", org_id="org-t", effective_permissions=eff_stg)
                app.dependency_overrides[toolbox.get_cluster_access] = lambda: acc_stg
                self.assertEqual(
                    client.post(f"{base}/terminal/sessions", json={"preset": "ubuntu", "namespace": "kube-system"}).status_code,
                    403,
                )
                s_stg = client.post(f"{base}/terminal/sessions", json={"preset": "ubuntu", "namespace": "staging"})
                self.assertEqual(s_stg.status_code, 200)
                sid_stg = s_stg.json()["id"]
                roles = [v for v in acc_stg.created_objects.values() if v.get("kind") == "Role"]
                rbs = [v for v in acc_stg.created_objects.values() if v.get("kind") == "RoleBinding"]
                self.assertEqual({r["metadata"]["namespace"] for r in roles}, {"staging", "dev"})
                self.assertEqual({rb["metadata"]["namespace"] for rb in rbs}, {"staging", "dev"})
                for rb in rbs:
                    self.assertEqual(rb["subjects"][0]["namespace"], "staging")

                # Verify rbac_resources_json persisted & idle 300s reaper cleans up all objects
                with tc._db_session() as sdb:
                    rec = sdb.get(tc.ConnectorSessionRecord, sid_stg)
                    self.assertEqual(len(rec.rbac_resources_json), 4)
                    rec.last_activity = time.time() - 310
                    sdb.commit()
                tc._ACTIVITY_TIMESTAMPS.pop(sid_stg, None)
                with patch.object(tc, "build_connector_cluster_access", AsyncMock(return_value=acc_stg)):
                    asyncio.run(tc._expire_idle_sessions_once())
                self.assertEqual(acc_stg.created_objects, {})

                # 4. Pod creation failure triggers immediate SA + RBAC cleanup
                acc_fail = FakeRbacK8sAccess(user_email="stg@t.io", org_id="org-t", effective_permissions=eff_stg, fail_pod_create=True)
                app.dependency_overrides[toolbox.get_cluster_access] = lambda: acc_fail
                fail_res = client.post(f"{base}/terminal/sessions", json={"preset": "ubuntu", "namespace": "staging"})
                self.assertGreaterEqual(fail_res.status_code, 500)
                self.assertEqual(acc_fail.created_objects, {})

                # 5. WS attach re-checks pods/exec and closes 1008 if revoked after ticket issuance
                acc_ws = FakeRbacK8sAccess(user_email="stg@t.io", org_id="org-t", effective_permissions=eff_stg)
                app.dependency_overrides[toolbox.get_cluster_access] = lambda: acc_ws
                s_ws = client.post(f"{base}/terminal/sessions", json={"preset": "ubuntu", "namespace": "staging"}).json()
                tkt = client.post(f"{base}/terminal/sessions/{s_ws['id']}/ticket", json={}).json()["ticket"]
                acc_ws_revoked = FakeRbacK8sAccess(user_email="stg@t.io", org_id="org-t", effective_permissions=eff_view)
                ws_mock = MagicMock()
                ws_mock.scope = {"subprotocols": [tc.TERMINAL_SUBPROTOCOL, f"ticket.{tkt}"]}
                ws_mock.close = AsyncMock()
                with patch.object(tc, "build_connector_cluster_access", AsyncMock(return_value=acc_ws_revoked)):
                    asyncio.run(tc.connector_attach_ws("111122223333", "us-east-1", "demo-eks", s_ws["id"], ws_mock))
                ws_mock.close.assert_awaited_once_with(code=1008)

                # 6. Namespace-restricted operator (deny kube-system) when GET /api/v1/namespaces fails:
                # falls back safely to requested namespace only (never grants kube-system or ClusterRole)
                class FailingNsAccess(FakeRbacK8sAccess):
                    async def api_request(self, method: str, path: str, **kwargs):
                        if method.upper() == "GET" and path == "/api/v1/namespaces":
                            raise HTTPException(503, "namespaces listing failed")
                        return await super().api_request(method, path, **kwargs)

                with db.session_scope() as session:
                    pol_op_ks = OrgAccessPolicyRecord(
                        id="pol-op-ks", org_id="org-t", name="deny-ks",
                        rules_json=[{"effect": "deny", "clusters": ["*"], "namespaces": ["kube-system"], "k8sResources": ["*"], "actions": ["*"], "platformScopes": []}],
                    )
                    session.add(pol_op_ks)
                    session.flush()
                    session.add(OrgPolicyBindingRecord(id="b-op-ks", org_id="org-t", policy_id="pol-op-ks", subject_type="user", subject_id="op@t.io"))
                tc._OPTIONS_CACHE.clear()
                eff_op_ks = rbac_policy.resolve_effective_permissions("org-t", "op@t.io", db=db)
                acc_fail_ns = FailingNsAccess(user_email="op@t.io", org_id="org-t", effective_permissions=eff_op_ks)
                app.dependency_overrides[toolbox.get_cluster_access] = lambda: acc_fail_ns
                r_fail_ns = client.post(f"{base}/terminal/sessions", json={"preset": "ubuntu", "namespace": "default"})
                self.assertEqual(r_fail_ns.status_code, 200)
                self.assertFalse(any(v.get("kind") == "ClusterRole" for v in acc_fail_ns.created_objects.values()))
                self.assertEqual(
                    {v["metadata"].get("namespace") for v in acc_fail_ns.created_objects.values() if v.get("kind") == "Role"},
                    {"default"},
                )
                client.delete(f"{base}/terminal/sessions/{r_fail_ns.json()['id']}")

            db.engine.dispose()

    def test_apply_forged_namespace_cluster_scoped_resource_rejected(self):
        with tempfile.TemporaryDirectory() as tmp:
            db = DatabaseManager(f"sqlite:///{tmp}/regress.db")
            db.init_schema()
            mgr = connections.ConnectionManager(db=db)
            sm = StateManager(db=db)
            client = self._build_full_client(db, mgr, sm)

            class ClusterScopedFakeAccess(FakeRbacK8sAccess):
                async def api_request(self, method: str, path: str, **kwargs):
                    if method.upper() == "GET" and path == "/apis/rbac.authorization.k8s.io/v1":
                        return {
                            "groupVersion": "rbac.authorization.k8s.io/v1",
                            "resources": [
                                {"name": "clusterroles", "kind": "ClusterRole", "namespaced": False, "verbs": ["get", "list", "create"]},
                            ],
                        }
                    return await super().api_request(method, path, **kwargs)

            with db.session_scope() as session:
                session.add(OrganizationRecord(
                    id="org-reg", slug="org-reg", name="Reg Org", account_type="organization",
                    dek_enc=db.generate_wrapped_dek(), created_by="owner@reg.io",
                ))
                session.flush()
                session.add_all([
                    OrgMembershipRecord(org_id="org-reg", user_email="owner@reg.io", base_role="owner"),
                    OrgMembershipRecord(org_id="org-reg", user_email="op@reg.io", base_role="operator"),
                    OrgMembershipRecord(org_id="org-reg", user_email="stg@reg.io", base_role="custom"),
                ])
                pol_stg_star = OrgAccessPolicyRecord(
                    id="pol-stg-star", org_id="org-reg", name="stg-star",
                    rules_json=[{
                        "effect": "allow",
                        "clusters": ["demo-eks"],
                        "namespaces": ["staging"],
                        "k8sResources": ["*"],
                        "actions": ["view", "create", "edit"],
                        "platformScopes": ["clusters:read"],
                    }],
                )
                pol_op_deny = OrgAccessPolicyRecord(
                    id="pol-op-deny", org_id="org-reg", name="op-deny-ks",
                    rules_json=[
                        {"effect": "deny", "clusters": ["*"], "namespaces": ["kube-system"], "k8sResources": ["*"], "actions": ["*"], "platformScopes": []},
                        {"effect": "deny", "clusters": ["*"], "namespaces": ["*"], "k8sResources": ["secrets"], "actions": ["*"], "platformScopes": []},
                    ],
                )
                session.add_all([pol_stg_star, pol_op_deny])
                session.flush()
                session.add_all([
                    OrgPolicyBindingRecord(id="b-stg", org_id="org-reg", policy_id="pol-stg-star", subject_type="user", subject_id="stg@reg.io"),
                    OrgPolicyBindingRecord(id="b-op", org_id="org-reg", policy_id="pol-op-deny", subject_type="user", subject_id="op@reg.io"),
                ])

            eff_stg = rbac_policy.resolve_effective_permissions("org-reg", "stg@reg.io", db=db)
            eff_op = rbac_policy.resolve_effective_permissions("org-reg", "op@reg.io", db=db)
            kbase = "/api/kubernetes/111122223333/us-east-1/demo-eks"

            # 1. Staging-only user MUST be blocked (403) from applying a cluster-scoped ClusterRole
            # even if metadata.namespace is forged to "staging", and multi-doc apply must reject before doc 1 runs.
            acc_stg = ClusterScopedFakeAccess(user_email="stg@reg.io", org_id="org-reg", effective_permissions=eff_stg)
            client.app.dependency_overrides[explorer.get_cluster_access] = lambda: acc_stg
            forged_multi_yaml = (
                "apiVersion: v1\nkind: ConfigMap\nmetadata:\n  name: cm-ok\n  namespace: staging\n"
                "---\n"
                "apiVersion: rbac.authorization.k8s.io/v1\nkind: ClusterRole\nmetadata:\n  name: evil-cr\n  namespace: staging\n"
            )
            r_apply = client.post(f"{kbase}/resources/apply", json={"yaml": forged_multi_yaml})
            self.assertEqual(r_apply.status_code, 403, msg=f"Expected 403 for forged ClusterRole namespace, got {r_apply.status_code}: {r_apply.text}")
            self.assertEqual([c for c in acc_stg.calls if c[0] == "POST"], [])
            db.engine.dispose()

    def test_namespace_restricted_node_detail_and_cluster_scoped_consistency(self):
        with tempfile.TemporaryDirectory() as tmp:
            db = DatabaseManager(f"sqlite:///{tmp}/regress_nodes.db")
            db.init_schema()
            mgr = connections.ConnectionManager(db=db)
            sm = StateManager(db=db)
            client = self._build_full_client(db, mgr, sm)

            with db.session_scope() as session:
                session.add(OrganizationRecord(
                    id="org-reg2", slug="org-reg2", name="Reg Org 2", account_type="organization",
                    dek_enc=db.generate_wrapped_dek(), created_by="owner@reg.io",
                ))
                session.flush()
                session.add(OrgMembershipRecord(org_id="org-reg2", user_email="op@reg.io", base_role="operator"))
                pol_op_deny = OrgAccessPolicyRecord(
                    id="pol-op-deny", org_id="org-reg2", name="op-deny-ks",
                    rules_json=[
                        {"effect": "deny", "clusters": ["*"], "namespaces": ["kube-system"], "k8sResources": ["*"], "actions": ["*"], "platformScopes": []},
                        {"effect": "deny", "clusters": ["*"], "namespaces": ["*"], "k8sResources": ["secrets"], "actions": ["*"], "platformScopes": []},
                    ],
                )
                session.add(pol_op_deny)
                session.flush()
                session.add(OrgPolicyBindingRecord(
                    id="b-op", org_id="org-reg2", policy_id="pol-op-deny", subject_type="user", subject_id="op@reg.io"
                ))

            eff_op = rbac_policy.resolve_effective_permissions("org-reg2", "op@reg.io", db=db)
            acc_op = FakeRbacK8sAccess(user_email="op@reg.io", org_id="org-reg2", effective_permissions=eff_op)
            client.app.dependency_overrides[explorer.get_cluster_access] = lambda: acc_op
            kbase = "/api/kubernetes/111122223333/us-east-1/demo-eks"

            self.assertEqual(client.get(f"{kbase}/resources/core/v1/nodes").status_code, 403)
            self.assertEqual(client.get(f"{kbase}/resources/core/v1/nodes/node-1").status_code, 403)
            self.assertEqual(client.delete(f"{kbase}/resources/core/v1/nodes/node-1").status_code, 403)
            r_node_detail = client.get(f"{kbase}/nodes/node-1/detail")
            if r_node_detail.status_code == 200:
                leaked_ns = {p.get("namespace") for p in r_node_detail.json().get("pods", [])}
                self.assertNotIn("kube-system", leaked_ns)
            self.assertEqual(r_node_detail.status_code, 403, msg="Expected 403 for /nodes/node-1/detail under namespace-restricted access")
            db.engine.dispose()

    def test_explorer_http_cache_isolation_across_policy_and_group_changes(self):
        with tempfile.TemporaryDirectory() as tmp:
            db = DatabaseManager(f"sqlite:///{tmp}/regress_cache.db")
            db.init_schema()
            mgr = connections.ConnectionManager(db=db)
            sm = StateManager(db=db)
            client = self._build_full_client(db, mgr, sm)
            cache = explorer.get_cache()
            if hasattr(cache, "_entries"):
                cache._entries.clear()

            with db.session_scope() as session:
                session.add(OrganizationRecord(
                    id="org-reg3", slug="org-reg3", name="Reg Org 3", account_type="organization",
                    dek_enc=db.generate_wrapped_dek(), created_by="owner@reg.io",
                ))
                session.flush()
                session.add(OrgMembershipRecord(org_id="org-reg3", user_email="cust@reg.io", base_role="custom"))
                session.add(OrgGroupRecord(id="grp-dev", org_id="org-reg3", name="devs"))
                session.add(OrgAccessPolicyRecord(
                    id="pol-stg", org_id="org-reg3", name="stg-only",
                    rules_json=[{"effect": "allow", "clusters": ["demo-eks"], "namespaces": ["staging"], "k8sResources": ["pods"], "actions": ["view"], "platformScopes": []}],
                ))
                session.add(OrgAccessPolicyRecord(
                    id="pol-dev", org_id="org-reg3", name="dev-only",
                    rules_json=[{"effect": "allow", "clusters": ["demo-eks"], "namespaces": ["dev"], "k8sResources": ["pods", "deployments"], "actions": ["view"], "platformScopes": []}],
                ))
                session.flush()
                session.add(OrgPolicyBindingRecord(
                    id="b-stg", org_id="org-reg3", policy_id="pol-stg", subject_type="user", subject_id="cust@reg.io"
                ))

            async def dynamic_access():
                eff_now = rbac_policy.resolve_effective_permissions("org-reg3", "cust@reg.io", db=db)
                return FakeRbacK8sAccess(
                    user_email="cust@reg.io", org_id="org-reg3", cluster_name="demo-eks", effective_permissions=eff_now
                )

            with patch.object(explorer, "get_db", return_value=db):
                client.app.dependency_overrides[explorer.get_cluster_access] = dynamic_access
                kbase = "/api/kubernetes/111122223333/us-east-1/demo-eks"

                r_s1 = client.get(f"{kbase}/summary")
                r_k1 = client.get(f"{kbase}/kinds")
                r_p1 = client.get(f"{kbase}/resources/core/v1/pods")
                self.assertEqual(r_s1.status_code, 200)
                self.assertEqual(r_s1.json()["pods"]["total"], 1)
                self.assertEqual({i["resource"] for i in r_k1.json()["items"]}, {"pods"})
                self.assertEqual([p["namespace"] for p in r_p1.json()["items"]], ["staging"])

                with db.session_scope() as session:
                    session.add(OrgGroupMemberRecord(group_id="grp-dev", user_email="cust@reg.io"))
                    session.add(OrgPolicyBindingRecord(
                        id="b-dev", org_id="org-reg3", policy_id="pol-dev", subject_type="group", subject_id="grp-dev"
                    ))

                r_s2 = client.get(f"{kbase}/summary")
                r_k2 = client.get(f"{kbase}/kinds")
                r_p2 = client.get(f"{kbase}/resources/core/v1/pods")
                self.assertEqual(r_s2.status_code, 200)
                self.assertEqual(r_s2.json()["pods"]["total"], 2)
                self.assertIn("deployments", {i["resource"] for i in r_k2.json()["items"]})
                self.assertEqual({p["namespace"] for p in r_p2.json()["items"]}, {"staging", "dev"})

                with db.session_scope() as session:
                    session.query(OrgGroupMemberRecord).filter(OrgGroupMemberRecord.user_email == "cust@reg.io").delete()
                    session.query(OrgPolicyBindingRecord).filter(OrgPolicyBindingRecord.id == "b-stg").delete()

                self.assertEqual(client.get(f"{kbase}/summary").status_code, 403)
                self.assertEqual(client.get(f"{kbase}/kinds").status_code, 403)
                self.assertEqual(client.get(f"{kbase}/resources/core/v1/pods").status_code, 403)

            db.engine.dispose()

    def test_invite_privilege_escalation_blocked(self):
        with tempfile.TemporaryDirectory() as tmp:
            db = DatabaseManager(f"sqlite:///{tmp}/inv_esc.db")
            db.init_schema()
            mgr = connections.ConnectionManager(db=db)
            sm = StateManager(db=db)
            client = self._build_full_client(db, mgr, sm)

            with db.session_scope() as session:
                session.add(OrganizationRecord(
                    id="org-inv", slug="org-inv", name="Inv Org", account_type="organization",
                    dek_enc=db.generate_wrapped_dek(), created_by="owner@inv.io",
                ))
                session.flush()
                session.add_all([
                    OrgMembershipRecord(org_id="org-inv", user_email="owner@inv.io", base_role="owner"),
                    OrgMembershipRecord(org_id="org-inv", user_email="admin@inv.io", base_role="admin"),
                    OrgMembershipRecord(org_id="org-inv", user_email="mgr@inv.io", base_role="viewer"),
                    OrgGroupRecord(id="grp-adm", org_id="org-inv", name="priv-group"),
                    OrgAccessPolicyRecord(
                        id="pol-mem", org_id="org-inv", name="delegated-members",
                        rules_json=[{
                            "effect": "allow", "clusters": [], "namespaces": [],
                            "k8sResources": [], "actions": [], "platformScopes": ["members:manage"],
                        }],
                    ),
                    OrgAccessPolicyRecord(
                        id="pol-grp", org_id="org-inv", name="delegated-groups",
                        rules_json=[{
                            "effect": "allow", "clusters": [], "namespaces": [],
                            "k8sResources": [], "actions": [], "platformScopes": ["groups:manage"],
                        }],
                    ),
                ])
                session.flush()
                session.add(OrgPolicyBindingRecord(
                    id="b-mem", org_id="org-inv", policy_id="pol-mem", subject_type="user", subject_id="mgr@inv.io"
                ))

            with patch.object(org_context, "get_db", return_value=db), \
                 patch.object(rbac_policy, "get_db", return_value=db), \
                 patch.object(auth, "_require_auth_dependency", None):
                mgr_hdr = {"X-User-Email": "mgr@inv.io"}
                adm_hdr = {"X-User-Email": "admin@inv.io"}

                # Delegated members:manage (non-admin) cannot invite admin or owner, nor assign groupIds without groups:manage
                self.assertEqual(
                    client.post("/api/orgs/org-inv/invites", headers=mgr_hdr, json={"email": "x@inv.io", "baseRole": "admin"}).status_code,
                    403,
                )
                self.assertEqual(
                    client.post("/api/orgs/org-inv/invites", headers=mgr_hdr, json={"email": "x@inv.io", "baseRole": "owner"}).status_code,
                    403,
                )
                self.assertEqual(
                    client.post("/api/orgs/org-inv/invites", headers=mgr_hdr, json={"email": "x@inv.io", "baseRole": "viewer", "groupIds": ["grp-adm"]}).status_code,
                    403,
                )
                self.assertEqual(
                    client.post("/api/orgs/org-inv/invites", headers=mgr_hdr, json={"email": "v@inv.io", "baseRole": "viewer"}).status_code,
                    201,
                )

                # Adding groups:manage allows groupIds for non-admin, but inviting admin/owner remains 403
                with db.session_scope() as session:
                    session.add(OrgPolicyBindingRecord(
                        id="b-grp", org_id="org-inv", policy_id="pol-grp", subject_type="user", subject_id="mgr@inv.io"
                    ))
                self.assertEqual(
                    client.post("/api/orgs/org-inv/invites", headers=mgr_hdr, json={"email": "v2@inv.io", "baseRole": "viewer", "groupIds": ["grp-adm"]}).status_code,
                    201,
                )
                self.assertEqual(
                    client.post("/api/orgs/org-inv/invites", headers=mgr_hdr, json={"email": "x@inv.io", "baseRole": "admin"}).status_code,
                    403,
                )

                # Org admin can invite admin + assign groupIds, still cannot invite owner
                self.assertEqual(
                    client.post("/api/orgs/org-inv/invites", headers=adm_hdr, json={"email": "a2@inv.io", "baseRole": "admin", "groupIds": ["grp-adm"]}).status_code,
                    201,
                )
                self.assertEqual(
                    client.post("/api/orgs/org-inv/invites", headers=adm_hdr, json={"email": "o2@inv.io", "baseRole": "owner"}).status_code,
                    403,
                )

            db.engine.dispose()

    def test_mixed_wildcard_and_namespace_specific_compile_and_terminal_pod(self):
        with tempfile.TemporaryDirectory() as tmp:
            db = DatabaseManager(f"sqlite:///{tmp}/mixed_ns.db")
            db.init_schema()
            with db.session_scope() as session:
                session.add(OrganizationRecord(
                    id="org-mix", slug="org-mix", name="Mix Org", account_type="organization",
                    dek_enc=db.generate_wrapped_dek(), created_by="owner@mix.io",
                ))
                session.flush()
                session.add(OrgMembershipRecord(org_id="org-mix", user_email="mix@mix.io", base_role="viewer"))
                session.add(OrgAccessPolicyRecord(
                    id="pol-mix", org_id="org-mix", name="stg-exec",
                    rules_json=[{
                        "effect": "allow", "clusters": ["demo-eks"], "namespaces": ["staging"],
                        "k8sResources": ["pods"], "actions": ["exec", "edit"], "platformScopes": [],
                    }],
                ))
                session.flush()
                session.add(OrgPolicyBindingRecord(
                    id="b-mix", org_id="org-mix", policy_id="pol-mix", subject_type="user", subject_id="mix@mix.io"
                ))

            eff = rbac_policy.resolve_effective_permissions("org-mix", "mix@mix.io", db=db)
            self.assertFalse(rbac_policy.is_namespace_restricted(eff, "demo-eks"))

            compiled = rbac_policy.compile_k8s_rbac_rules(
                eff, "demo-eks", known_namespaces=["default", "staging", "dev"]
            )
            self.assertFalse(compiled["isClusterAdmin"])
            self.assertFalse(compiled["clusterWide"])
            self.assertEqual(sorted(compiled["namespaces"].keys()), ["default", "dev", "staging"])

            stg_res_verbs = {(tuple(r["resources"]), tuple(r["verbs"])) for r in compiled["namespaces"]["staging"]}
            def_res_verbs = {(tuple(r["resources"]), tuple(r["verbs"])) for r in compiled["namespaces"]["default"]}
            self.assertTrue(any("pods/exec" in res and "create" in verbs for res, verbs in stg_res_verbs))
            self.assertTrue(any("pods/ephemeralcontainers" in res and "patch" in verbs for res, verbs in stg_res_verbs))
            self.assertFalse(any("pods/exec" in res for res, _ in def_res_verbs))
            self.assertFalse(any("create" in verbs or "patch" in verbs for _, verbs in def_res_verbs))

            cluster_res = {r for pr in compiled["clusterRules"] for r in pr["resources"]}
            cluster_verbs = {v for pr in compiled["clusterRules"] for v in pr["verbs"]}
            self.assertIn("nodes", cluster_res)
            self.assertIn("namespaces", cluster_res)
            self.assertNotIn("pods", cluster_res)
            self.assertNotIn("pods/exec", cluster_res)
            self.assertEqual(cluster_verbs, {"get", "list", "watch"})

            app = FastAPI()
            app.include_router(toolbox.router)
            app.include_router(explorer.router)
            client = TestClient(app, base_url="https://terminal.example.org")
            acc = FakeRbacK8sAccess(user_email="mix@mix.io", org_id="org-mix", cluster_name="demo-eks", effective_permissions=eff)
            app.dependency_overrides[toolbox.get_cluster_access] = lambda: acc
            app.dependency_overrides[explorer.get_cluster_access] = lambda: acc

            # Explorer node detail remains allowed (200) and pods list has all viewable pods
            r_node = client.get("/api/kubernetes/111122223333/us-east-1/demo-eks/nodes/node-1/detail")
            self.assertEqual(r_node.status_code, 200)

            with patch.object(tc, "get_db", return_value=db), \
                 patch.object(toolbox, "require_stream_transport", return_value=None):
                s_res = client.post(
                    "/api/kubernetes/111122223333/us-east-1/demo-eks/terminal/sessions",
                    json={"preset": "ubuntu", "namespace": "staging"},
                )
                self.assertEqual(s_res.status_code, 200)
                roles_by_ns = {
                    v["metadata"]["namespace"]: v
                    for v in acc.created_objects.values()
                    if v.get("kind") == "Role"
                }
                self.assertIn("staging", roles_by_ns)
                self.assertIn("default", roles_by_ns)
                stg_role_res = {r for pr in roles_by_ns["staging"]["rules"] for r in pr["resources"]}
                def_role_res = {r for pr in roles_by_ns["default"]["rules"] for r in pr["resources"]}
                self.assertIn("pods/exec", stg_role_res)
                self.assertNotIn("pods/exec", def_role_res)
                cr_objs = [v for v in acc.created_objects.values() if v.get("kind") == "ClusterRole"]
                self.assertEqual(len(cr_objs), 1)
                self.assertIn("nodes", {r for pr in cr_objs[0]["rules"] for r in pr["resources"]})
                client.delete(f"/api/kubernetes/111122223333/us-east-1/demo-eks/terminal/sessions/{s_res.json()['id']}")
                self.assertEqual(acc.created_objects, {})

            db.engine.dispose()

    def test_rbac_resolution_failure_fails_closed_when_org_id_set(self):
        fake_conn = SimpleNamespace(accessKey="AKIAFAKE", secretKey="SECFAKE", region="us-east-1")
        fake_mgr = MagicMock()
        fake_mgr.get_connection_for_account = AsyncMock(return_value=fake_conn)
        fake_info = {
            "arn": "arn:aws:eks:us-east-1:111122223333:cluster/demo-eks",
            "endpoint": "https://demo-eks.us-east-1.eks.amazonaws.com",
            "certificateAuthority": {"data": "LS0tLS1CRUdJTiBDRVJUSUZJQ0FURS0tLS0tCg=="},
            "version": "1.32",
            "status": "ACTIVE",
        }

        with patch.object(ca, "_CONNECTOR_MANAGER", fake_mgr), \
             patch.object(ca, "_describe_eks_cluster_cached", return_value=fake_info), \
             patch.object(ca, "ConnectorClusterAccess", side_effect=lambda *args, **kwargs: SimpleNamespace(effective_permissions=kwargs.get("effective_permissions"), org_id=kwargs.get("org_id"))):
            # An unscoped workspace identity must never resolve to unscoped connector access.
            for unscoped_org, unscoped_email in [(None, "u@x.io"), ("org-1", "")]:
                with self.assertRaises(HTTPException) as ctx:
                    asyncio.run(ca.build_connector_cluster_access(
                        unscoped_email, "urn:tesserak:connector", "111122223333", "us-east-1", "demo-eks",
                        org_id=unscoped_org
                    ))
                self.assertEqual(ctx.exception.status_code, 403)

            # org_id set + RBAC resolution error -> fails closed with HTTP 503
            with patch.object(ca, "resolve_effective_permissions", side_effect=RuntimeError("db offline")):
                with self.assertRaises(HTTPException) as ctx:
                    asyncio.run(ca.build_connector_cluster_access(
                        "u@x.io", "urn:tesserak:connector", "111122223333", "us-east-1", "demo-eks", org_id="org-1"
                    ))
                self.assertEqual(ctx.exception.status_code, 503)

        app = FastAPI()
        app.include_router(ca.router)
        app.include_router(explorer.router)
        client = TestClient(app)
        clusters = [{"accountId": "111122223333", "region": "us-east-1", "name": "demo-eks", "status": "ACTIVE"}]

        with patch.object(ca, "_connector_identity", AsyncMock(return_value=("u@x.io", int(time.time()) + 3600, "urn:tesserak:connector"))), \
             patch.object(ca, "_resolve_connector_org_id", AsyncMock(return_value="org-1")), \
             patch.object(ca, "_list_connector_clusters", AsyncMock(return_value=clusters)):
            with patch.object(ca, "resolve_effective_permissions", side_effect=RuntimeError("db offline")):
                self.assertEqual(client.get("/api/kubernetes/clusters").status_code, 503)
            with patch.object(explorer, "resolve_effective_permissions", side_effect=RuntimeError("db offline")):
                self.assertEqual(client.get("/api/kubernetes/fleet-summary").status_code, 503)

    def test_terminal_launch_invalidates_stale_session_on_policy_fingerprint_change(self):
        with tempfile.TemporaryDirectory() as tmp:
            db = DatabaseManager(f"sqlite:///{tmp}/term_fp.db")
            db.init_schema()
            with db.session_scope() as session:
                session.add(OrganizationRecord(
                    id="org-fp", slug="org-fp", name="FP Org", account_type="organization",
                    dek_enc=db.generate_wrapped_dek(), created_by="owner@fp.io",
                ))
                session.flush()
                session.add(OrgMembershipRecord(org_id="org-fp", user_email="op@fp.io", base_role="operator"))

            app = FastAPI()
            app.include_router(toolbox.router)
            client = TestClient(app, base_url="https://terminal.example.org")
            base = "/api/kubernetes/111122223333/us-east-1/demo-eks"

            eff1 = rbac_policy.resolve_effective_permissions("org-fp", "op@fp.io", db=db)
            acc = FakeRbacK8sAccess(user_email="op@fp.io", org_id="org-fp", effective_permissions=eff1)
            app.dependency_overrides[toolbox.get_cluster_access] = lambda: acc

            with patch.object(tc, "get_db", return_value=db), \
                 patch.object(toolbox, "require_stream_transport", return_value=None):
                tc._ensure_tables()
                cols = {c["name"] for c in inspect(db.engine).get_columns("connector_terminal_sessions")}
                self.assertIn("policy_fingerprint", cols)

                r1 = client.post(f"{base}/terminal/sessions", json={"preset": "ubuntu", "namespace": "default"})
                self.assertEqual(r1.status_code, 200)
                sid1 = r1.json()["id"]

                # Calling launch again with identical permissions reuses sid1
                r1_reuse = client.post(f"{base}/terminal/sessions", json={"preset": "ubuntu", "namespace": "default"})
                self.assertEqual(r1_reuse.status_code, 200)
                self.assertEqual(r1_reuse.json()["id"], sid1)

                # Restrict permissions (deny secrets) -> policy_fingerprint changes
                with db.session_scope() as session:
                    session.add(OrgAccessPolicyRecord(
                        id="pol-no-sec", org_id="org-fp", name="deny-sec",
                        rules_json=[{"effect": "deny", "clusters": ["*"], "namespaces": ["*"], "k8sResources": ["secrets"], "actions": ["*"], "platformScopes": []}],
                    ))
                    session.flush()
                    session.add(OrgPolicyBindingRecord(
                        id="b-no-sec", org_id="org-fp", policy_id="pol-no-sec", subject_type="user", subject_id="op@fp.io"
                    ))
                eff2 = rbac_policy.resolve_effective_permissions("org-fp", "op@fp.io", db=db)
                self.assertNotEqual(eff1.policy_fingerprint, eff2.policy_fingerprint)
                acc.effective_permissions = eff2

                # Launch invalidates sid1, cleans up its pod/RBAC, and creates fresh sid2 with new ClusterRole
                r2 = client.post(f"{base}/terminal/sessions", json={"preset": "ubuntu", "namespace": "default"})
                self.assertEqual(r2.status_code, 200)
                sid2 = r2.json()["id"]
                self.assertNotEqual(sid2, sid1)

                with tc._db_session() as sdb:
                    old_rec = sdb.get(tc.ConnectorSessionRecord, sid1)
                    new_rec = sdb.get(tc.ConnectorSessionRecord, sid2)
                    self.assertEqual(old_rec.status, "ended")
                    self.assertTrue(old_rec.cleanup_done)
                    self.assertEqual(new_rec.policy_fingerprint, eff2.policy_fingerprint)

                self.assertFalse(any(sid1[:10] in k for k in acc.created_objects))
                cr_objs = [v for v in acc.created_objects.values() if v.get("kind") == "ClusterRole"]
                self.assertEqual(len(cr_objs), 1)
                self.assertNotIn("secrets", {r for pr in cr_objs[0]["rules"] for r in pr["resources"]})
                client.delete(f"{base}/terminal/sessions/{sid2}")

            db.engine.dispose()

    def test_fail_closed_base_role_none_cluster_listing_and_fleet_summary(self):
        with tempfile.TemporaryDirectory() as tmp:
            db = DatabaseManager(f"sqlite:///{tmp}/none_role.db")
            db.init_schema()
            with db.session_scope() as session:
                session.add(OrganizationRecord(
                    id="org-none", slug="org-none", name="None Org", account_type="organization",
                    dek_enc=db.generate_wrapped_dek(), created_by="owner@none.io",
                ))
                session.flush()
                session.add(OrgMembershipRecord(org_id="org-none", user_email="owner@none.io", base_role="owner"))

            # Outsider has no membership -> resolve_effective_permissions returns base_role="none"
            eff_none = rbac_policy.resolve_effective_permissions("org-none", "outsider@none.io", db=db)
            self.assertEqual(eff_none.base_role, "none")

            app = FastAPI()
            app.include_router(ca.router)
            app.include_router(explorer.router)
            client = TestClient(app)
            clusters = [
                {"accountId": "111122223333", "region": "us-east-1", "name": "demo-eks", "status": "ACTIVE"},
                {"accountId": "111122223333", "region": "us-east-1", "name": "prod-eks", "status": "ACTIVE"},
            ]

            with patch.object(ca, "get_db", return_value=db), \
                 patch.object(explorer, "get_db", return_value=db), \
                 patch.object(ca, "_connector_identity", AsyncMock(return_value=("outsider@none.io", int(time.time()) + 3600, "urn:tesserak:connector"))), \
                 patch.object(ca, "_resolve_connector_org_id", AsyncMock(return_value="org-none")), \
                 patch.object(ca, "_list_connector_clusters", AsyncMock(return_value=clusters)):
                r_list = client.get("/api/kubernetes/clusters")
                self.assertEqual(r_list.status_code, 200)
                self.assertEqual(r_list.json()["clusters"], [])

                r_fleet = client.get("/api/kubernetes/fleet-summary")
                self.assertEqual(r_fleet.status_code, 200)
                self.assertEqual(r_fleet.json()["clusters"], [])

            db.engine.dispose()

    def test_mixed_wildcard_deployments_and_staging_pods_explorer_and_summary(self):
        with tempfile.TemporaryDirectory() as tmp:
            db = DatabaseManager(f"sqlite:///{tmp}/mixed_res.db")
            db.init_schema()
            with db.session_scope() as session:
                session.add(OrganizationRecord(
                    id="org-mres", slug="org-mres", name="Mixed Res Org", account_type="organization",
                    dek_enc=db.generate_wrapped_dek(), created_by="owner@mres.io",
                ))
                session.flush()
                session.add(OrgMembershipRecord(org_id="org-mres", user_email="mres@mres.io", base_role="custom"))
                session.add(OrgAccessPolicyRecord(
                    id="pol-mres", org_id="org-mres", name="wild-deploy-stg-pods",
                    rules_json=[
                        {
                            "effect": "allow", "clusters": ["*"], "namespaces": ["*"],
                            "k8sResources": ["deployments"], "actions": ["view"], "platformScopes": [],
                        },
                        {
                            "effect": "allow", "clusters": ["demo-eks"], "namespaces": ["staging"],
                            "k8sResources": ["pods", "events"], "actions": ["view", "logs", "exec"], "platformScopes": [],
                        },
                    ],
                ))
                session.flush()
                session.add(OrgPolicyBindingRecord(
                    id="b-mres", org_id="org-mres", policy_id="pol-mres", subject_type="user", subject_id="mres@mres.io"
                ))

            eff = rbac_policy.resolve_effective_permissions("org-mres", "mres@mres.io", db=db)
            self.assertFalse(rbac_policy.is_namespace_restricted(eff, "demo-eks"))
            self.assertFalse(rbac_policy.is_namespace_restricted(eff, "demo-eks", resource="deployments", action="view"))
            self.assertTrue(rbac_policy.is_namespace_restricted(eff, "demo-eks", resource="pods", action="view"))
            self.assertTrue(rbac_policy.is_namespace_restricted(eff, "demo-eks", resource="events", action="view"))

            class MixedResourceFakeAccess(FakeRbacK8sAccess):
                async def api_request(self, method: str, path: str, **kwargs):
                    m = method.upper()
                    if m == "GET" and path == "/apis/apps/v1/deployments":
                        return {
                            "items": [
                                {"apiVersion": "apps/v1", "kind": "Deployment", "metadata": {"name": "web-stg", "namespace": "staging", "uid": "dep-1"}, "spec": {"replicas": 1}, "status": {"readyReplicas": 1}},
                                {"apiVersion": "apps/v1", "kind": "Deployment", "metadata": {"name": "coredns", "namespace": "kube-system", "uid": "dep-2"}, "spec": {"replicas": 2}, "status": {"readyReplicas": 2}},
                                {"apiVersion": "apps/v1", "kind": "Deployment", "metadata": {"name": "api-dev", "namespace": "dev", "uid": "dep-3"}, "spec": {"replicas": 1}, "status": {"readyReplicas": 1}},
                            ],
                            "metadata": {},
                        }
                    if m == "GET" and path == "/api/v1/events":
                        return {
                            "items": [
                                {"apiVersion": "v1", "kind": "Event", "metadata": {"name": "ev-stg", "namespace": "staging", "uid": "ev-1"}, "reason": "Started", "type": "Normal"},
                                {"apiVersion": "v1", "kind": "Event", "metadata": {"name": "ev-ks", "namespace": "kube-system", "uid": "ev-2"}, "reason": "Scheduled", "type": "Normal"},
                            ],
                            "metadata": {},
                        }
                    return await super().api_request(method, path, **kwargs)

            app = FastAPI()
            app.include_router(explorer.router)
            client = TestClient(app)
            acc = MixedResourceFakeAccess(user_email="mres@mres.io", org_id="org-mres", cluster_name="demo-eks", effective_permissions=eff)
            app.dependency_overrides[explorer.get_cluster_access] = lambda: acc
            base = "/api/kubernetes/111122223333/us-east-1/demo-eks"

            # /summary counts only staging pods and omits nodes instead of 403
            r_sum = client.get(f"{base}/summary")
            self.assertEqual(r_sum.status_code, 200)
            self.assertIsNone(r_sum.json()["nodes"])
            self.assertEqual(r_sum.json()["pods"]["total"], 1)

            # /resources/core/v1/pods returns only staging pods
            r_pods = client.get(f"{base}/resources/core/v1/pods")
            self.assertEqual(r_pods.status_code, 200)
            self.assertEqual([p["namespace"] for p in r_pods.json()["items"]], ["staging"])

            # /resources/apps/v1/deployments returns all namespaces
            r_deps = client.get(f"{base}/resources/apps/v1/deployments")
            self.assertEqual(r_deps.status_code, 200)
            self.assertEqual({d["namespace"] for d in r_deps.json()["items"]}, {"staging", "kube-system", "dev"})

            # /events returns only staging events
            r_ev = client.get(f"{base}/events")
            self.assertEqual(r_ev.status_code, 200)
            self.assertEqual([e["namespace"] for e in r_ev.json()["items"]], ["staging"])

            # Adding a deny on deployments in kube-system restricts deployments too
            with db.session_scope() as session:
                session.add(OrgAccessPolicyRecord(
                    id="pol-deny-ks-dep", org_id="org-mres", name="deny-ks-dep",
                    rules_json=[{
                        "effect": "deny", "clusters": ["*"], "namespaces": ["kube-system"],
                        "k8sResources": ["deployments"], "actions": ["view"], "platformScopes": [],
                    }],
                ))
                session.flush()
                session.add(OrgPolicyBindingRecord(
                    id="b-mres-deny", org_id="org-mres", policy_id="pol-deny-ks-dep", subject_type="user", subject_id="mres@mres.io"
                ))
            eff2 = rbac_policy.resolve_effective_permissions("org-mres", "mres@mres.io", db=db)
            self.assertTrue(rbac_policy.is_namespace_restricted(eff2, "demo-eks", resource="deployments", action="view"))
            acc.effective_permissions = eff2
            r_deps2 = client.get(f"{base}/resources/apps/v1/deployments")
            self.assertEqual(r_deps2.status_code, 200)
            self.assertEqual({d["namespace"] for d in r_deps2.json()["items"]}, {"staging", "dev"})

            db.engine.dispose()

    def test_wildcard_probes_and_no_slice_beyond_five(self):
        with tempfile.TemporaryDirectory() as tmp:
            db = DatabaseManager(f"sqlite:///{tmp}/probes.db")
            db.init_schema()
            with db.session_scope() as session:
                session.add(OrganizationRecord(
                    id="org-prb", slug="org-prb", name="Probe Org", account_type="organization",
                    dek_enc=db.generate_wrapped_dek(), created_by="owner@prb.io",
                ))
                session.flush()
                session.add_all([
                    OrgMembershipRecord(org_id="org-prb", user_email="v1@prb.io", base_role="viewer"),
                    OrgMembershipRecord(org_id="org-prb", user_email="v2@prb.io", base_role="viewer"),
                    OrgMembershipRecord(org_id="org-prb", user_email="v3@prb.io", base_role="viewer"),
                    OrgMembershipRecord(org_id="org-prb", user_email="many@prb.io", base_role="custom"),
                ])
                # 1. Viewer with deny on default, staging, app (still allowed on other namespaces!)
                pol_3ns = OrgAccessPolicyRecord(
                    id="pol-3ns", org_id="org-prb", name="deny-3-ns",
                    rules_json=[{
                        "effect": "deny", "clusters": ["*"], "namespaces": ["default", "staging", "app"],
                        "k8sResources": ["*"], "actions": ["*"], "platformScopes": [],
                    }],
                )
                # 2. Viewer with deny on "*" namespaces -> completely denied
                pol_all_ns = OrgAccessPolicyRecord(
                    id="pol-all-ns", org_id="org-prb", name="deny-all-ns",
                    rules_json=[{
                        "effect": "deny", "clusters": ["*"], "namespaces": ["*"],
                        "k8sResources": ["*"], "actions": ["*"], "platformScopes": [],
                    }],
                )
                # 3. Viewer with deny on pods, deployments, services -> still allowed on configmaps/events
                pol_3res = OrgAccessPolicyRecord(
                    id="pol-3res", org_id="org-prb", name="deny-3-res",
                    rules_json=[{
                        "effect": "deny", "clusters": ["*"], "namespaces": ["*"],
                        "k8sResources": ["pods", "deployments", "services"], "actions": ["*"], "platformScopes": [],
                    }],
                )
                # 4. Custom user with >5 namespaces and >5 resources where first 5 are denied
                pol_many = OrgAccessPolicyRecord(
                    id="pol-many", org_id="org-prb", name="many-ns-res",
                    rules_json=[
                        {
                            "effect": "allow", "clusters": ["demo-eks"],
                            "namespaces": ["aa-1", "aa-2", "aa-3", "aa-4", "aa-5", "zz-allowed"],
                            "k8sResources": ["configmaps", "cronjobs", "daemonsets", "deployments", "endpoints", "services"],
                            "actions": ["view"], "platformScopes": [],
                        },
                        {
                            "effect": "deny", "clusters": ["demo-eks"],
                            "namespaces": ["aa-1", "aa-2", "aa-3", "aa-4", "aa-5"],
                            "k8sResources": ["*"], "actions": ["*"], "platformScopes": [],
                        },
                        {
                            "effect": "deny", "clusters": ["demo-eks"],
                            "namespaces": ["*"],
                            "k8sResources": ["configmaps", "cronjobs", "daemonsets", "deployments", "endpoints"],
                            "actions": ["*"], "platformScopes": [],
                        },
                    ],
                )
                session.add_all([pol_3ns, pol_all_ns, pol_3res, pol_many])
                session.flush()
                session.add_all([
                    OrgPolicyBindingRecord(id="b-1", org_id="org-prb", policy_id="pol-3ns", subject_type="user", subject_id="v1@prb.io"),
                    OrgPolicyBindingRecord(id="b-2", org_id="org-prb", policy_id="pol-all-ns", subject_type="user", subject_id="v2@prb.io"),
                    OrgPolicyBindingRecord(id="b-3", org_id="org-prb", policy_id="pol-3res", subject_type="user", subject_id="v3@prb.io"),
                    OrgPolicyBindingRecord(id="b-4", org_id="org-prb", policy_id="pol-many", subject_type="user", subject_id="many@prb.io"),
                ])

            eff_v1 = rbac_policy.resolve_effective_permissions("org-prb", "v1@prb.io", db=db)
            eff_v2 = rbac_policy.resolve_effective_permissions("org-prb", "v2@prb.io", db=db)
            eff_v3 = rbac_policy.resolve_effective_permissions("org-prb", "v3@prb.io", db=db)
            eff_many = rbac_policy.resolve_effective_permissions("org-prb", "many@prb.io", db=db)

            self.assertTrue(ca._has_cluster_k8s_view(eff_v1, "demo-eks"))
            self.assertTrue(explorer._has_cluster_k8s_view(eff_v1, "demo-eks"))
            self.assertTrue(explorer._has_any_ns_view(eff_v1, "demo-eks", None, "pods"))

            self.assertFalse(ca._has_cluster_k8s_view(eff_v2, "demo-eks"))
            self.assertFalse(explorer._has_cluster_k8s_view(eff_v2, "demo-eks"))
            self.assertFalse(explorer._has_any_ns_view(eff_v2, "demo-eks", None, "pods"))

            self.assertTrue(ca._has_cluster_k8s_view(eff_v3, "demo-eks"))
            self.assertTrue(explorer._has_cluster_k8s_view(eff_v3, "demo-eks"))

            self.assertTrue(ca._has_cluster_k8s_view(eff_many, "demo-eks"))
            self.assertTrue(explorer._has_cluster_k8s_view(eff_many, "demo-eks"))
            self.assertTrue(explorer._has_any_ns_view(eff_many, "demo-eks", None, "services"))

            db.engine.dispose()

    def test_case_insensitive_namespace_normalization_and_compilation(self):
        norm = rbac_policy.normalize_policy_rule({
            "effect": "allow",
            "clusters": ["demo-eks"],
            "namespaces": ["Staging", " Dev "],
            "k8sResources": ["Pods"],
            "actions": ["View", "Exec"],
            "platformScopes": ["Clusters:Read"],
        })
        self.assertEqual(norm["namespaces"], ["dev", "staging"])
        self.assertTrue(rbac_policy._namespace_matches(["Staging"], "staging"))
        self.assertTrue(rbac_policy._namespace_matches(["staging"], "Staging"))

        with tempfile.TemporaryDirectory() as tmp:
            db = DatabaseManager(f"sqlite:///{tmp}/case_ns.db")
            db.init_schema()
            with db.session_scope() as session:
                session.add(OrganizationRecord(
                    id="org-case", slug="org-case", name="Case Org", account_type="organization",
                    dek_enc=db.generate_wrapped_dek(), created_by="owner@case.io",
                ))
                session.flush()
                session.add(OrgMembershipRecord(org_id="org-case", user_email="u@case.io", base_role="custom"))
                # Simulate a policy stored with mixed-case namespace
                session.add(OrgAccessPolicyRecord(
                    id="pol-case", org_id="org-case", name="mixed-case-ns",
                    rules_json=[{
                        "effect": "allow", "clusters": ["demo-eks"], "namespaces": ["Staging"],
                        "k8sResources": ["pods"], "actions": ["view", "exec"], "platformScopes": [],
                    }],
                ))
                session.flush()
                session.add(OrgPolicyBindingRecord(
                    id="b-case", org_id="org-case", policy_id="pol-case", subject_type="user", subject_id="u@case.io"
                ))

            eff = rbac_policy.resolve_effective_permissions("org-case", "u@case.io", db=db)
            self.assertTrue(rbac_policy.can_k8s_permission(eff, "demo-eks", "staging", "pods", "view"))
            self.assertTrue(rbac_policy.can_k8s_permission(eff, "demo-eks", "Staging", "pods", "exec"))
            self.assertFalse(rbac_policy.can_k8s_permission(eff, "demo-eks", "default", "pods", "view"))

            compiled = rbac_policy.compile_k8s_rbac_rules(eff, "demo-eks", known_namespaces=["Staging", "Default"])
            self.assertEqual(list(compiled["namespaces"].keys()), ["staging"])

            db.engine.dispose()

    def test_explicit_deny_blocks_admin_on_rbac_management_routes(self):
        with tempfile.TemporaryDirectory() as tmp:
            db = DatabaseManager(f"sqlite:///{tmp}/admin_deny.db")
            db.init_schema()
            mgr = connections.ConnectionManager(db=db)
            sm = StateManager(db=db)
            client = self._build_full_client(db, mgr, sm)

            with db.session_scope() as session:
                session.add(OrganizationRecord(
                    id="org-ad", slug="org-ad", name="Admin Deny Org", account_type="organization",
                    dek_enc=db.generate_wrapped_dek(), created_by="owner@ad.io",
                ))
                session.flush()
                session.add_all([
                    OrgMembershipRecord(org_id="org-ad", user_email="owner@ad.io", base_role="owner"),
                    OrgMembershipRecord(org_id="org-ad", user_email="adm-nomem@ad.io", base_role="admin"),
                    OrgMembershipRecord(org_id="org-ad", user_email="adm-nogrp@ad.io", base_role="admin"),
                    OrgMembershipRecord(org_id="org-ad", user_email="adm-nopol@ad.io", base_role="admin"),
                    OrgMembershipRecord(org_id="org-ad", user_email="target@ad.io", base_role="viewer"),
                    OrgGroupRecord(id="grp-ad", org_id="org-ad", name="ad-group"),
                    OrgAccessPolicyRecord(
                        id="pol-ad-base", org_id="org-ad", name="base-pol",
                        rules_json=[{"effect": "allow", "clusters": ["*"], "namespaces": ["default"], "k8sResources": ["pods"], "actions": ["view"], "platformScopes": []}],
                    ),
                    OrgAccessPolicyRecord(
                        id="pol-deny-mem", org_id="org-ad", name="deny-members-manage",
                        rules_json=[{"effect": "deny", "clusters": [], "namespaces": [], "k8sResources": [], "actions": [], "platformScopes": ["members:manage"]}],
                    ),
                    OrgAccessPolicyRecord(
                        id="pol-deny-grp", org_id="org-ad", name="deny-groups-manage",
                        rules_json=[{"effect": "deny", "clusters": [], "namespaces": [], "k8sResources": [], "actions": [], "platformScopes": ["groups:manage"]}],
                    ),
                    OrgAccessPolicyRecord(
                        id="pol-deny-pol", org_id="org-ad", name="deny-policies-manage",
                        rules_json=[{"effect": "deny", "clusters": [], "namespaces": [], "k8sResources": [], "actions": [], "platformScopes": ["policies:manage"]}],
                    ),
                ])
                session.flush()
                session.add_all([
                    OrgInviteRecord(
                        id="inv-ad", org_id="org-ad", email="pending@ad.io", base_role="viewer",
                        group_ids_json=[], token_hash="hash-inv-ad", status="pending",
                        invited_by="owner@ad.io", expires_at=datetime.utcnow() + timedelta(days=7),
                    ),
                    OrgPolicyBindingRecord(
                        id="bnd-target", org_id="org-ad", policy_id="pol-ad-base",
                        subject_type="user", subject_id="target@ad.io",
                    ),
                    OrgPolicyBindingRecord(
                        id="bnd-deny-mem", org_id="org-ad", policy_id="pol-deny-mem",
                        subject_type="user", subject_id="adm-nomem@ad.io",
                    ),
                    OrgPolicyBindingRecord(
                        id="bnd-deny-grp", org_id="org-ad", policy_id="pol-deny-grp",
                        subject_type="user", subject_id="adm-nogrp@ad.io",
                    ),
                    OrgPolicyBindingRecord(
                        id="bnd-deny-pol", org_id="org-ad", policy_id="pol-deny-pol",
                        subject_type="user", subject_id="adm-nopol@ad.io",
                    ),
                ])

            with patch.object(org_context, "get_db", return_value=db), \
                 patch.object(rbac_policy, "get_db", return_value=db), \
                 patch.object(auth, "_require_auth_dependency", None):
                h_mem = {"X-User-Email": "adm-nomem@ad.io"}
                h_grp = {"X-User-Email": "adm-nogrp@ad.io"}
                h_pol = {"X-User-Email": "adm-nopol@ad.io"}
                h_own = {"X-User-Email": "owner@ad.io"}

                # Admin denied members:manage -> 403 on member & invite endpoints
                self.assertEqual(client.patch("/api/orgs/org-ad/members/target@ad.io", headers=h_mem, json={"baseRole": "operator"}).status_code, 403)
                self.assertEqual(client.delete("/api/orgs/org-ad/members/target@ad.io", headers=h_mem).status_code, 403)
                self.assertEqual(client.get("/api/orgs/org-ad/invites", headers=h_mem).status_code, 403)
                self.assertEqual(client.post("/api/orgs/org-ad/invites", headers=h_mem, json={"email": "new@ad.io", "baseRole": "viewer"}).status_code, 403)
                self.assertEqual(client.delete("/api/orgs/org-ad/invites/inv-ad", headers=h_mem).status_code, 403)

                # Admin denied groups:manage -> 403 on invite with groupIds and all group management routes
                self.assertEqual(client.post("/api/orgs/org-ad/invites", headers=h_grp, json={"email": "new2@ad.io", "baseRole": "viewer", "groupIds": ["grp-ad"]}).status_code, 403)
                self.assertEqual(client.post("/api/orgs/org-ad/groups", headers=h_grp, json={"name": "g2"}).status_code, 403)
                self.assertEqual(client.patch("/api/orgs/org-ad/groups/grp-ad", headers=h_grp, json={"name": "g-renamed"}).status_code, 403)
                self.assertEqual(client.delete("/api/orgs/org-ad/groups/grp-ad", headers=h_grp).status_code, 403)
                self.assertEqual(client.put("/api/orgs/org-ad/groups/grp-ad/members", headers=h_grp, json={"members": ["target@ad.io"]}).status_code, 403)

                # Admin denied policies:manage -> 403 on all policy and binding management routes
                self.assertEqual(client.post("/api/orgs/org-ad/policies", headers=h_pol, json={"name": "p2", "rules": []}).status_code, 403)
                self.assertEqual(client.patch("/api/orgs/org-ad/policies/pol-ad-base", headers=h_pol, json={"name": "p-renamed"}).status_code, 403)
                self.assertEqual(client.delete("/api/orgs/org-ad/policies/pol-ad-base", headers=h_pol).status_code, 403)
                self.assertEqual(client.post("/api/orgs/org-ad/policy-bindings", headers=h_pol, json={"policyId": "pol-ad-base", "subjectType": "group", "subjectId": "grp-ad"}).status_code, 403)
                self.assertEqual(client.delete("/api/orgs/org-ad/policy-bindings/bnd-target", headers=h_pol).status_code, 403)

                # Owner remains permitted
                self.assertEqual(client.get("/api/orgs/org-ad/invites", headers=h_own).status_code, 200)
                self.assertEqual(client.patch("/api/orgs/org-ad/groups/grp-ad", headers=h_own, json={"description": "updated"}).status_code, 200)
                self.assertEqual(client.patch("/api/orgs/org-ad/policies/pol-ad-base", headers=h_own, json={"description": "updated"}).status_code, 200)

            db.engine.dispose()

    def test_mixed_wildcard_and_named_namespace_cluster_rules_compilation(self):
        with tempfile.TemporaryDirectory() as tmp:
            db = DatabaseManager(f"sqlite:///{tmp}/mixed_wild_compile.db")
            db.init_schema()
            with db.session_scope() as session:
                session.add(OrganizationRecord(
                    id="org-mwc", slug="org-mwc", name="Mixed Wild Compile Org", account_type="organization",
                    dek_enc=db.generate_wrapped_dek(), created_by="owner@mwc.io",
                ))
                session.flush()
                session.add_all([
                    OrgMembershipRecord(org_id="org-mwc", user_email="viewer-deny@mwc.io", base_role="viewer"),
                    OrgMembershipRecord(org_id="org-mwc", user_email="custom-allow@mwc.io", base_role="custom"),
                    OrgAccessPolicyRecord(
                        id="pol-deny-nodes-mix", org_id="org-mwc", name="deny-nodes-mixed-ns",
                        rules_json=[{
                            "effect": "deny",
                            "clusters": ["*"],
                            "namespaces": ["*", "kube-system"],
                            "k8sResources": ["nodes"],
                            "actions": ["view"],
                            "platformScopes": [],
                        }],
                    ),
                    OrgAccessPolicyRecord(
                        id="pol-allow-star-mix", org_id="org-mwc", name="allow-star-mixed-ns",
                        rules_json=[{
                            "effect": "allow",
                            "clusters": ["*"],
                            "namespaces": ["*", "staging"],
                            "k8sResources": ["*"],
                            "actions": ["view"],
                            "platformScopes": [],
                        }],
                    ),
                ])
                session.flush()
                session.add_all([
                    OrgPolicyBindingRecord(
                        id="bnd-v-deny", org_id="org-mwc", policy_id="pol-deny-nodes-mix",
                        subject_type="user", subject_id="viewer-deny@mwc.io",
                    ),
                    OrgPolicyBindingRecord(
                        id="bnd-c-allow", org_id="org-mwc", policy_id="pol-allow-star-mix",
                        subject_type="user", subject_id="custom-allow@mwc.io",
                    ),
                ])

            # 1. viewer + explicit deny with namespaces=["*", "kube-system"] on nodes:view
            eff_view_deny = rbac_policy.resolve_effective_permissions("org-mwc", "viewer-deny@mwc.io", db=db)
            self.assertFalse(rbac_policy.can_k8s_permission(eff_view_deny, "demo-eks", None, "nodes", "view"))
            self.assertTrue(rbac_policy.can_k8s_permission(eff_view_deny, "demo-eks", None, "namespaces", "view"))
            compiled_view_deny = rbac_policy.compile_k8s_rbac_rules(
                eff_view_deny, "demo-eks", known_namespaces=["default", "kube-system"]
            )
            self.assertFalse(compiled_view_deny["isClusterAdmin"])
            self.assertFalse(compiled_view_deny["clusterWide"])
            deny_cluster_res = {r for pr in compiled_view_deny["clusterRules"] for r in pr["resources"]}
            self.assertNotIn("nodes", deny_cluster_res)
            self.assertIn("namespaces", deny_cluster_res)

            # 2. custom + explicit allow with namespaces=["*", "staging"], k8sResources=["*"], actions=["view"]
            eff_cust_allow = rbac_policy.resolve_effective_permissions("org-mwc", "custom-allow@mwc.io", db=db)
            self.assertTrue(rbac_policy.can_k8s_permission(eff_cust_allow, "demo-eks", None, "nodes", "view"))
            compiled_cust_allow = rbac_policy.compile_k8s_rbac_rules(eff_cust_allow, "demo-eks")
            self.assertFalse(compiled_cust_allow["isClusterAdmin"])
            self.assertFalse(compiled_cust_allow["clusterWide"])
            allow_cluster_res = {r for pr in compiled_cust_allow["clusterRules"] for r in pr["resources"]}
            self.assertIn("nodes", allow_cluster_res)
            self.assertIn("namespaces", allow_cluster_res)
            self.assertIn("staging", compiled_cust_allow["namespaces"])

            db.engine.dispose()

    def test_personal_workspace_rejects_invites_while_organization_allows_invites(self):
        with tempfile.TemporaryDirectory() as tmp:
            db = DatabaseManager(f"sqlite:///{tmp}/personal_invite_block.db")
            db.init_schema()
            mgr = connections.ConnectionManager(db=db)
            sm = StateManager(db=db)
            client = self._build_full_client(db, mgr, sm)

            with patch.object(org_context, "get_db", return_value=db), \
                 patch.object(rbac_policy, "get_db", return_value=db), \
                 patch.object(auth, "_require_auth_dependency", None):
                orgs_res = client.get("/api/orgs", headers={"X-User-Email": "solo@acme.io"})
                self.assertEqual(orgs_res.status_code, 200)
                personal_org_id = orgs_res.json()["activeOrgId"]

                # Personal workspace invite must be blocked with HTTP 400
                blocked_res = client.post(
                    f"/api/orgs/{personal_org_id}/invites",
                    headers={"X-User-Email": "solo@acme.io"},
                    json={"email": "teammate@acme.io", "baseRole": "viewer"},
                )
                self.assertEqual(blocked_res.status_code, 400)
                self.assertEqual(
                    blocked_res.json()["detail"],
                    "Personal workspaces are private to a single owner. Create an Organization workspace to invite teammates.",
                )
                with db.session_scope() as session:
                    self.assertEqual(
                        session.query(OrgInviteRecord).filter_by(org_id=personal_org_id).count(),
                        0,
                    )

                # Team/organization workspace invite succeeds with HTTP 201
                team_res = client.post(
                    "/api/orgs",
                    headers={"X-User-Email": "solo@acme.io"},
                    json={"name": "Solo Team", "accountType": "organization"},
                )
                self.assertEqual(team_res.status_code, 201)
                team_org_id = team_res.json()["id"]

                allowed_res = client.post(
                    f"/api/orgs/{team_org_id}/invites",
                    headers={"X-User-Email": "solo@acme.io"},
                    json={"email": "teammate@acme.io", "baseRole": "viewer"},
                )
                self.assertEqual(allowed_res.status_code, 201)
                self.assertEqual(allowed_res.json()["invite"]["email"], "teammate@acme.io")

            db.engine.dispose()

    def test_community_addon_routes_enforce_k8s_permission(self):
        """Community-addon helm routes must enforce the deny-first per-cluster/namespace
        k8s engine, not just the platform-scope layer.

        The helm/kubectl sinks run with the org connector's cluster authority, so a caller
        denied the target cluster/namespace must get 403 before execution. Regression guard
        for `main.py:community-addons-routes:missing-require_k8s_permission`.
        """
        with tempfile.TemporaryDirectory() as tmp:
            db = DatabaseManager(f"sqlite:///{tmp}/addons_routes.db")
            db.init_schema()
            mgr = connections.ConnectionManager(db=db)
            sm = StateManager(db=db)
            client = self._build_full_client(db, mgr, sm)

            with patch.object(org_context, "get_db", return_value=db), \
                 patch.object(rbac_policy, "get_db", return_value=db), \
                 patch.object(tesserak_router, "get_db", return_value=db), \
                 patch.object(tesserak_router, "connection_manager", mgr), \
                 patch.object(backend_main, "get_db", return_value=db), \
                 patch.object(backend_main, "connection_manager", mgr), \
                 patch.object(backend_main, "state_manager", sm), \
                 patch.object(ca, "get_db", return_value=db), \
                 patch.object(explorer, "get_db", return_value=db), \
                 patch.object(auth, "_require_auth_dependency", None):

                with db.session_scope() as session:
                    session.add(OrganizationRecord(
                        id="org-a", slug="org-a", name="Org Addons", account_type="organization",
                        dek_enc=db.generate_wrapped_dek(), created_by="owner@r.io",
                    ))
                    session.flush()
                    session.add_all([
                        OrgMembershipRecord(org_id="org-a", user_email="owner@r.io", base_role="owner"),
                        # k8s denied everywhere, but keeps operator platform scopes
                        OrgMembershipRecord(org_id="org-a", user_email="deny@r.io", base_role="operator"),
                        # addon platform scope with zero k8s rules
                        OrgMembershipRecord(org_id="org-a", user_email="addononly@r.io", base_role="custom"),
                        # pods/deployments view in app-ns, secrets denied
                        OrgMembershipRecord(org_id="org-a", user_email="nosecret@r.io", base_role="custom"),
                    ])
                    session.add_all([
                        OrgAccessPolicyRecord(
                            id="pol-deny-all", org_id="org-a", name="deny-all-k8s",
                            rules_json=[{
                                "effect": "deny", "clusters": ["*"], "namespaces": ["*"],
                                "k8sResources": ["*"], "actions": ["*"], "platformScopes": [],
                            }],
                        ),
                        OrgAccessPolicyRecord(
                            id="pol-addon-only", org_id="org-a", name="addon-scope-no-k8s",
                            rules_json=[{
                                "effect": "allow", "clusters": [], "namespaces": [],
                                "k8sResources": [], "actions": [],
                                "platformScopes": ["clusters:addons", "clusters:read"],
                            }],
                        ),
                        OrgAccessPolicyRecord(
                            id="pol-no-secret", org_id="org-a", name="app-ns-no-secrets",
                            rules_json=[
                                {
                                    "effect": "allow", "clusters": ["*"], "namespaces": ["app-ns"],
                                    "k8sResources": ["pods", "deployments"], "actions": ["view"],
                                    "platformScopes": ["clusters:read"],
                                },
                                {
                                    "effect": "deny", "clusters": ["*"], "namespaces": ["*"],
                                    "k8sResources": ["secrets"], "actions": ["*"], "platformScopes": [],
                                },
                            ],
                        ),
                    ])
                    session.flush()
                    session.add_all([
                        OrgPolicyBindingRecord(
                            id="b-deny", org_id="org-a", policy_id="pol-deny-all",
                            subject_type="user", subject_id="deny@r.io",
                        ),
                        OrgPolicyBindingRecord(
                            id="b-addon", org_id="org-a", policy_id="pol-addon-only",
                            subject_type="user", subject_id="addononly@r.io",
                        ),
                        OrgPolicyBindingRecord(
                            id="b-nosec", org_id="org-a", policy_id="pol-no-secret",
                            subject_type="user", subject_id="nosecret@r.io",
                        ),
                    ])

                # install_community_addon is awaited; the two *_sync helpers run in a thread.
                rec_install = AsyncMock(return_value={"id": "ingress-nginx"})
                rec_uninstall = MagicMock(return_value={"id": "ingress-nginx"})
                rec_details = MagicMock(return_value={"releaseName": "argocd"})

                # Stub only the AWS boundary and the execution helpers — never the gate.
                with patch.object(backend_main, "_resolve_account_connection",
                                  AsyncMock(return_value=SimpleNamespace(region="us-east-1"))), \
                     patch.object(backend_main, "install_community_addon", new=rec_install), \
                     patch.object(backend_main, "_uninstall_community_addon_sync", new=rec_uninstall), \
                     patch.object(backend_main, "_fetch_community_addon_details_sync", new=rec_details):

                    deny_hdr = {"X-User-Email": "deny@r.io", "X-Org-Id": "org-a"}
                    addon_hdr = {"X-User-Email": "addononly@r.io", "X-Org-Id": "org-a"}
                    owner_hdr = {"X-User-Email": "owner@r.io", "X-Org-Id": "org-a"}

                    # --- Engine cross-check: the platform layer passes, the k8s layer does not.
                    eff_deny = rbac_policy.resolve_effective_permissions("org-a", "deny@r.io", db=db)
                    self.assertTrue(rbac_policy.can_platform_permission(eff_deny, "clusters:addons"))
                    with self.assertRaises(HTTPException) as ctx:
                        rbac_policy.require_k8s_permission(
                            eff_deny, "prod", "ingress-nginx", "deployments", "edit")
                    self.assertEqual(ctx.exception.status_code, 403)

                    # --- k8s-denied operator is blocked on all three routes, sink never reached.
                    for hdr in (deny_hdr, addon_hdr):
                        rec_install.reset_mock(); rec_uninstall.reset_mock(); rec_details.reset_mock()

                        r = client.post(
                            "/clusters/prod/community-addons", headers=hdr,
                            json={"addonId": "ingress-nginx"},
                        )
                        self.assertEqual(r.status_code, 403, msg=f"install: {r.text}")
                        self.assertEqual(rec_install.call_count, 0)

                        r = client.delete("/clusters/prod/community-addons/ingress-nginx", headers=hdr)
                        self.assertEqual(r.status_code, 403, msg=f"uninstall: {r.text}")
                        self.assertEqual(rec_uninstall.call_count, 0)

                        r = client.get(
                            "/clusters/prod/community-addons/ingress-nginx/details"
                            "?namespace=ingress-nginx&release_name=ingress-nginx",
                            headers=hdr,
                        )
                        self.assertEqual(r.status_code, 403, msg=f"details: {r.text}")
                        self.assertEqual(rec_details.call_count, 0)

                    # --- Positive control: the owner passes the same three routes.
                    r = client.post(
                        "/clusters/prod/community-addons", headers=owner_hdr,
                        json={"addonId": "ingress-nginx"},
                    )
                    self.assertNotEqual(r.status_code, 403, msg=f"owner install: {r.text}")
                    self.assertEqual(rec_install.call_count, 1)

                    r = client.delete("/clusters/prod/community-addons/ingress-nginx", headers=owner_hdr)
                    self.assertNotEqual(r.status_code, 403, msg=f"owner uninstall: {r.text}")
                    self.assertEqual(rec_uninstall.call_count, 1)

                    r = client.get(
                        "/clusters/prod/community-addons/ingress-nginx/details"
                        "?namespace=ingress-nginx&release_name=ingress-nginx",
                        headers=owner_hdr,
                    )
                    self.assertNotEqual(r.status_code, 403, msg=f"owner details: {r.text}")
                    self.assertEqual(rec_details.call_count, 1)

                # --- Secrets case: pods/deployments view is NOT enough for the details read.
                # `helm get values` reads the release's stored Secret, so gating only on
                # pods/view would leave the credential-bearing read open.
                with patch.object(backend_main, "_resolve_account_connection",
                                  AsyncMock(return_value=SimpleNamespace(region="us-east-1"))), \
                     patch.object(backend_main, "install_community_addon", new=rec_install), \
                     patch.object(backend_main, "_uninstall_community_addon_sync", new=rec_uninstall), \
                     patch.object(backend_main, "_fetch_community_addon_details_sync", new=rec_details):
                    nosecret_hdr = {"X-User-Email": "nosecret@r.io", "X-Org-Id": "org-a"}
                    eff_ns = rbac_policy.resolve_effective_permissions("org-a", "nosecret@r.io", db=db)
                    self.assertTrue(
                        rbac_policy.can_k8s_permission(eff_ns, "prod", "app-ns", "pods", "view"))
                    self.assertFalse(
                        rbac_policy.can_k8s_permission(eff_ns, "prod", "app-ns", "secrets", "view"))

                    rec_details.reset_mock()
                    r = client.get(
                        "/clusters/prod/community-addons/ingress-nginx/details"
                        "?namespace=app-ns&release_name=argocd",
                        headers=nosecret_hdr,
                    )
                    self.assertEqual(r.status_code, 403, msg=f"secrets gate: {r.text}")
                    self.assertEqual(rec_details.call_count, 0)

                # --- Default-role users are NOT newly blocked: operator wildcard allow rules pass.
                with patch.object(backend_main, "_resolve_account_connection",
                                  AsyncMock(return_value=SimpleNamespace(region="us-east-1"))), \
                     patch.object(backend_main, "install_community_addon", new=rec_install), \
                     patch.object(backend_main, "_uninstall_community_addon_sync", new=rec_uninstall), \
                     patch.object(backend_main, "_fetch_community_addon_details_sync", new=rec_details):
                    with db.session_scope() as session:
                        session.add(OrgMembershipRecord(
                            org_id="org-a", user_email="plainop@r.io", base_role="operator"))
                    plain_hdr = {"X-User-Email": "plainop@r.io", "X-Org-Id": "org-a"}
                    rec_install.reset_mock(); rec_details.reset_mock()
                    r = client.post(
                        "/clusters/prod/community-addons", headers=plain_hdr,
                        json={"addonId": "ingress-nginx"},
                    )
                    self.assertNotEqual(r.status_code, 403, msg=f"plain operator install: {r.text}")
                    r = client.get(
                        "/clusters/prod/community-addons/ingress-nginx/details"
                        "?namespace=ingress-nginx&release_name=ingress-nginx",
                        headers=plain_hdr,
                    )
                    self.assertNotEqual(r.status_code, 403, msg=f"plain operator details: {r.text}")

            db.engine.dispose()


if __name__ == "__main__":
    unittest.main()
