"""Unit tests for Tesserak AWS Connector mode: fleet, explorer, pod manifest, presets, custom image & 5m expiry."""
import os
import tempfile
import time
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import httpx
from fastapi import FastAPI
from fastapi.testclient import TestClient

import auth
import cluster_access as ca
import cluster_explorer as explorer
import toolbox
import toolbox_connector as tc
from db import DatabaseManager, MetadataCacheRecord


class FakeConnectorAccess:
    mode = "connector"
    requires_ssar = False

    def __init__(self):
        self.user_email = "devops@tesserak.io"
        self.issuer = "urn:tesserak:connector"
        self.subject = "sub-connector"
        self.principal_id = self.user_email
        self.account_id = "111111111111"
        self.region = "us-east-1"
        self.cluster_name = "demo-eks"
        self.cluster_arn = "arn:aws:eks:us-east-1:111111111111:cluster/demo-eks"
        self.namespace = None
        self.endpoint = "https://eks.example.internal"
        self.ca_sha256 = "0" * 64
        self.expires_at = int(time.time()) + 3600
        self.objects = {
            ("v1", "namespaces", None, "default"): {"metadata": {"name": "default", "uid": "ns-def"}, "status": {"phase": "Active"}},
            ("v1", "nodes", None, "ip-10-0-1-10.ec2.internal"): {
                "metadata": {
                    "name": "ip-10-0-1-10.ec2.internal",
                    "uid": "node-1",
                    "labels": {"node.kubernetes.io/instance-type": "t3.medium"},
                    "creationTimestamp": "2026-12-01T00:00:00Z",
                },
                "spec": {"unschedulable": False},
                "status": {
                    "capacity": {"cpu": "2", "memory": "4Gi", "pods": "17", "ephemeral-storage": "20Gi"},
                    "allocatable": {"cpu": "1930m", "memory": "3500Mi", "pods": "17", "ephemeral-storage": "18Gi"},
                    "conditions": [{"type": "Ready", "status": "True", "reason": "KubeletReady", "message": "ready"}],
                    "nodeInfo": {"kubeletVersion": "v1.33.1", "osImage": "AL2023", "kernelVersion": "6.1", "containerRuntimeVersion": "containerd://1.7", "architecture": "amd64"},
                    "addresses": [{"type": "InternalIP", "address": "10.0.1.10"}],
                },
            },
            ("v1", "pods", "default", "api-1"): {
                "metadata": {"name": "api-1", "namespace": "default", "uid": "pod-1", "creationTimestamp": "2026-12-04T00:00:00Z"},
                "spec": {"nodeName": "ip-10-0-1-10.ec2.internal", "containers": [{"name": "app", "resources": {"requests": {"cpu": "100m", "memory": "128Mi"}, "limits": {"cpu": "500m", "memory": "256Mi"}}}]},
                "status": {"phase": "Running", "podIP": "10.0.1.50", "containerStatuses": [{"name": "app", "ready": True, "restartCount": 1}]},
            },
            ("v1", "secrets", "default", "app-secret"): {
                "apiVersion": "v1",
                "kind": "Secret",
                "metadata": {"name": "app-secret", "namespace": "default", "uid": "sec-1"},
                "data": {"API_KEY": "c3VwZXItc2VjcmV0"},
            },
        }
        self.events = []
        self.deleted_paths = []
        self.applied_paths = []

    async def eks_connection(self):
        return SimpleNamespace(tls=None, token="fake", expires_at=time.time() + 60)

    async def api_request(self, method, path, *, params=None, json=None, metadata_only=False, content_type="application/json", raw_body=None):
        if method == "GET":
            if path == "/api":
                return {"versions": ["v1"]}
            if path == "/apis":
                return {"groups": [{"name": "apps", "preferredVersion": {"version": "v1"}}, {"name": "rbac.authorization.k8s.io", "preferredVersion": {"version": "v1"}}]}
            if path == "/api/v1":
                return {"groupVersion": "v1", "resources": [
                    {"name": "namespaces", "kind": "Namespace", "namespaced": False, "verbs": ["list", "get"]},
                    {"name": "nodes", "kind": "Node", "namespaced": False, "verbs": ["list", "get"]},
                    {"name": "pods", "kind": "Pod", "namespaced": True, "verbs": ["list", "get"]},
                    {"name": "events", "kind": "Event", "namespaced": True, "verbs": ["list", "get"]},
                    {"name": "secrets", "kind": "Secret", "namespaced": True, "verbs": ["list", "get"]},
                    {"name": "configmaps", "kind": "ConfigMap", "namespaced": True, "verbs": ["list", "get"]},
                ]}
            if path == "/apis/apps/v1":
                return {"groupVersion": "apps/v1", "resources": [{"name": "deployments", "kind": "Deployment", "namespaced": True, "verbs": ["list", "get"]}]}
            if path == "/apis/rbac.authorization.k8s.io/v1":
                return {"groupVersion": "rbac.authorization.k8s.io/v1", "resources": []}
            if path == "/version":
                return {"gitVersion": "v1.33.1-eks"}
            if path == "/apis/metrics.k8s.io/v1beta1/nodes":
                return {"items": []}
            if path.startswith("/apis/metrics.k8s.io/"):
                from fastapi import HTTPException
                raise HTTPException(404, "metrics not installed")
            if path == "/api/v1/nodes":
                return {"items": [v for (ver, res, ns, _), v in self.objects.items() if res == "nodes"], "metadata": {}}
            if path.startswith("/api/v1/nodes/"):
                name = path.rsplit("/", 1)[-1]
                return self.objects[("v1", "nodes", None, name)]
            if path == "/api/v1/namespaces":
                return {"items": [v for (ver, res, ns, _), v in self.objects.items() if res == "namespaces"], "metadata": {}}
            if path == "/api/v1/pods":
                items = [v for (ver, res, ns, _), v in self.objects.items() if res == "pods"]
                return {"items": items, "metadata": {}}
            if path == "/api/v1/events" or path.endswith("/events"):
                return {"items": self.events, "metadata": {}}
            if path == "/api/v1/namespaces/default/secrets/app-secret":
                return self.objects[("v1", "secrets", "default", "app-secret")]
            if path.startswith("/api/v1/namespaces/") and "/pods/" in path:
                parts = path.split("/")
                ns, name = parts[4], parts[6]
                if ("v1", "pods", ns, name) not in self.objects:
                    from fastapi import HTTPException
                    raise HTTPException(404, "not found")
                return self.objects[("v1", "pods", ns, name)]
        if method == "POST":
            self.applied_paths.append((path, json))
            meta = dict((json or {}).get("metadata") or {})
            meta.setdefault("uid", f"uid-{len(self.applied_paths)}")
            obj = {**(json or {}), "metadata": meta}
            if path.endswith("/pods"):
                ns = path.split("/")[4]
                ready = getattr(self, "pod_ready", True)
                obj["status"] = {
                    "phase": "Running" if ready else "Pending",
                    "containerStatuses": [{"name": tc.CONTAINER_NAME, "ready": bool(ready)}],
                }
                self.objects[("v1", "pods", ns, meta["name"])] = obj
                self.events.append({"type": "Normal", "reason": "Started", "message": f"Started {meta['name']}", "involvedObject": {"uid": meta["uid"]}})
            elif path.endswith("/configmaps"):
                ns = path.split("/")[4]
                self.objects[("v1", "configmaps", ns, meta["name"])] = obj
            return obj
        if method == "PATCH" and path.startswith("/api/v1/nodes/"):
            name = path.rsplit("/", 1)[-1]
            self.objects[("v1", "nodes", None, name)]["spec"]["unschedulable"] = bool(json["spec"]["unschedulable"])
            return self.objects[("v1", "nodes", None, name)]
        if method == "DELETE":
            self.deleted_paths.append(path)
            if "/pods/" in path:
                parts = path.split("/")
                self.objects.pop(("v1", "pods", parts[4], parts[6]), None)
            return {"status": "Success"}
        raise AssertionError(f"Unhandled request {method} {path}")


class ConnectorWorkspaceTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db_mgr = DatabaseManager(f"sqlite:///{os.path.join(self.tmp.name, 'connector.db')}")
        self.db_mgr.init_schema()
        tc._INITIALIZED_ENGINE_ID = None
        tc._OPTIONS_CACHE.clear()
        ca._FLEET_CACHE.clear()
        ca._DESCRIBE_CACHE.clear()
        explorer._CONNECTOR_KINDS_CACHE.clear()
        explorer._CONNECTOR_NODE_CACHE.clear()
        explorer._SUMMARY_CACHE.clear()
        auth._VERIFIED_JWT_CACHE.clear()
        patch.object(tc, "get_db", return_value=self.db_mgr).start()
        patch.object(explorer, "get_db", return_value=self.db_mgr).start()
        patch.object(ca, "get_db", return_value=self.db_mgr).start()
        patch.object(toolbox, "enrollments", return_value={}).start()
        patch.object(toolbox, "require_stream_transport").start()
        self.access = FakeConnectorAccess()
        patch.object(ca, "build_connector_cluster_access", AsyncMock(return_value=self.access)).start()
        self.addCleanup(patch.stopall)
        self.addCleanup(self.tmp.cleanup)
        self.addCleanup(self.db_mgr.engine.dispose)

        app = FastAPI()
        app.include_router(explorer.router)
        app.include_router(toolbox.router)
        app.dependency_overrides[explorer.get_cluster_access] = lambda: self.access
        app.dependency_overrides[toolbox.get_cluster_access] = lambda: self.access
        self.client = TestClient(app)
        self.base = "/api/kubernetes/111111111111/us-east-1/demo-eks"

    def test_explorer_node_detail_cordon_apply_and_secret_masking(self):
        kinds = self.client.get(f"{self.base}/kinds").json()["items"]
        self.assertIn("pods", {k["resource"] for k in kinds})

        secret = self.client.get(f"{self.base}/resources/core/v1/secrets/app-secret?namespace=default").json()
        self.assertTrue(secret["metadata_only"])
        self.assertNotIn("c3VwZXItc2VjcmV0", str(secret))
        self.assertIn("API_KEY", secret["manifest"]["data"])

        node_det = self.client.get(f"{self.base}/nodes/ip-10-0-1-10.ec2.internal/detail").json()
        self.assertEqual(node_det["overview"]["status"], "Ready")
        self.assertEqual(node_det["pods"][0]["name"], "api-1")

        cordon = self.client.patch(f"{self.base}/nodes/ip-10-0-1-10.ec2.internal/cordon", json={"unschedulable": True}).json()
        self.assertTrue(cordon["unschedulable"])

        applied = self.client.post(f"{self.base}/resources/apply", json={
            "yaml": "apiVersion: v1\nkind: ConfigMap\nmetadata:\n  name: demo-cm\ndata:\n  env: staging\n"
        }).json()
        self.assertEqual(applied["applied"][0]["action"], "created")
        self.assertEqual(applied["applied"][0]["namespace"], "default")

    def test_terminal_presets_custom_image_manifest_template_and_5min_expiry_relaunch(self):
        opts = self.client.get(f"{self.base}/terminal/options").json()
        self.assertTrue(opts["enabled"])
        self.assertEqual(opts["idleSeconds"], 300)
        preset_imgs = {p["id"]: p["image"] for p in opts["presets"]}
        self.assertEqual(preset_imgs["ubuntu"], "quay.io/devtron/ubuntu-k8s-utils:latest")
        self.assertEqual(preset_imgs["alpine"], "quay.io/devtron/alpine-k8s-utils:latest")
        self.assertEqual(preset_imgs["centos"], "quay.io/devtron/centos-k8s-utils:latest")
        self.assertEqual(preset_imgs["netshoot"], "quay.io/devtron/alpine-netshoot:latest")
        self.assertEqual(preset_imgs["k9s"], "quay.io/devtron/k9s-k8s-utils:latest")
        self.assertIn("while true; do sleep 600; done;", opts["manifestTemplateYaml"])

        # Invalid image blocked
        bad = self.client.post(f"{self.base}/terminal/sessions", json={"image": "bad; rm -rf /", "namespace": "default"})
        self.assertEqual(bad.status_code, 422)

        # Custom public image launches pod from pod_manifest.yaml
        s1 = self.client.post(f"{self.base}/terminal/sessions", json={
            "image": "nicolaka/netshoot:latest",
            "namespace": "default",
            "node": "ip-10-0-1-10.ec2.internal",
            "shell": "bash",
        }).json()
        self.assertEqual(s1["status"], "ready")
        self.assertEqual(s1["image"], "nicolaka/netshoot:latest")
        self.assertEqual(s1["manifest"]["spec"]["nodeName"], "ip-10-0-1-10.ec2.internal")
        self.assertEqual(s1["manifest"]["spec"]["containers"][0]["args"], ["-c", "while true; do sleep 600; done;"])

        # Advance time past 300s idle -> expires & deletes pod, SA, CRB
        with tc._db_session() as db:
            rec = db.get(tc.ConnectorSessionRecord, s1["id"])
            rec.last_activity = time.time() - 305
            db.commit()
        expired = self.client.get(f"{self.base}/terminal/sessions/{s1['id']}").json()
        self.assertEqual(expired["status"], "expired")
        self.assertTrue(any(f"/pods/{s1['podName']}" in p for p in self.access.deleted_paths))

        # Re-clicking / launching starts a brand-new pod session
        s2 = self.client.post(f"{self.base}/terminal/sessions", json={"preset": "k9s", "namespace": "default"}).json()
        self.assertNotEqual(s2["id"], s1["id"])
        self.assertEqual(s2["image"], "quay.io/devtron/k9s-k8s-utils:latest")
        self.assertEqual(s2["status"], "ready")

    def test_starting_pod_waits_beyond_5m_and_starts_idle_timer_once_ready(self):
        self.access.pod_ready = False
        s1 = self.client.post(f"{self.base}/terminal/sessions", json={
            "preset": "ubuntu",
            "namespace": "default",
        }).json()
        self.assertEqual(s1["status"], "starting")
        self.assertIsNone(s1["idleDeadline"])
        self.assertIsNone(s1["remainingSeconds"])

        # Advance 400s (>300s idle limit) while still Pending/starting -> must NOT expire!
        with tc._db_session() as db:
            rec = db.get(tc.ConnectorSessionRecord, s1["id"])
            rec.created_at = time.time() - 400
            rec.last_activity = time.time() - 400
            db.commit()
        still_starting = self.client.get(f"{self.base}/terminal/sessions/{s1['id']}").json()
        self.assertEqual(still_starting["status"], "starting")
        self.assertIsNone(still_starting["idleDeadline"])

        # Pod becomes ready -> transitions to ready & starts fresh 300s idle countdown
        pod_obj = self.access.objects[("v1", "pods", "default", s1["podName"])]
        pod_obj["status"] = {"phase": "Running", "containerStatuses": [{"name": tc.CONTAINER_NAME, "ready": True}]}
        became_ready = self.client.get(f"{self.base}/terminal/sessions/{s1['id']}").json()
        self.assertEqual(became_ready["status"], "ready")
        self.assertIsNotNone(became_ready["idleDeadline"])
        self.assertGreater(became_ready["remainingSeconds"], 250)
        self.assertLessEqual(became_ready["remainingSeconds"], 300)

    def test_fleet_discovery_uses_state_manager_caches_and_supports_refresh(self):
        fake_state = SimpleNamespace(
            list_user_clusters=lambda email: ["demo-eks"],
            get_cluster_state=lambda email, cname: {
                "last_updated": "2026-12-05T00:00:00Z",
                "state": {"accountId": "111111111111", "region": "ap-south-1"},
            },
        )
        fake_conn = SimpleNamespace(accessKey="AKIAFAKE", secretKey="SECRET", region="us-east-1")
        fake_mgr = SimpleNamespace(
            list_connections=AsyncMock(return_value=[fake_conn]),
            test_connection=AsyncMock(return_value=(True, "ok", "111111111111")),
        )
        fake_eks = SimpleNamespace(
            list_clusters=lambda: {"clusters": ["demo-eks"]},
            describe_cluster=lambda name: {
                "cluster": {
                    "arn": f"arn:aws:eks:ap-south-1:111111111111:cluster/{name}",
                    "name": name,
                    "status": "ACTIVE",
                    "version": "1.33",
                    "endpoint": "https://demo.ap-south-1.eks.amazonaws.com",
                }
            },
            close=lambda: None,
        )
        app = FastAPI()
        app.include_router(ca.router)
        client = TestClient(app)

        list_calls = []

        def fake_boto(service, **kwargs):
            self.assertEqual(service, "eks")
            reg = kwargs.get("region_name")
            list_calls.append(reg)
            if reg == "ap-south-1":
                return fake_eks
            return SimpleNamespace(list_clusters=lambda: {"clusters": []}, close=lambda: None)

        with patch.object(ca, "_CONNECTOR_STATE", fake_state), \
             patch.object(ca, "_CONNECTOR_MANAGER", fake_mgr), \
             patch.object(ca.boto3, "client", side_effect=fake_boto), \
             patch.object(ca, "_connector_identity", AsyncMock(return_value=("devops@tesserak.io", int(time.time()) + 3600, "urn:tesserak:connector"))):
            res1 = client.get("/api/kubernetes/clusters")
            self.assertEqual(res1.status_code, 200)
            clusters = res1.json()["clusters"]
            self.assertEqual(len(clusters), 1)
            self.assertEqual(clusters[0]["region"], "ap-south-1")
            self.assertGreaterEqual(len(list_calls), 2)

            # Second call serves from memory/DB cache without scanning AWS again
            before_count = len(list_calls)
            res2 = client.get("/api/kubernetes/clusters")
            self.assertEqual(res2.status_code, 200)
            self.assertEqual(len(list_calls), before_count)

            # Explicit refresh=true bypasses caches and re-scans AWS
            res3 = client.get("/api/kubernetes/clusters?refresh=true")
            self.assertEqual(res3.status_code, 200)
            self.assertGreater(len(list_calls), before_count)

    def test_auth0_jwt_verification_cache_hits_and_rejects_tampered_or_expired(self):
        import asyncio
        from fastapi import HTTPException

        dep_calls = []

        async def mock_dep(req):
            auth_h = req.headers.get("authorization", "")
            tok = auth_h.split(" ", 1)[1] if " " in auth_h else ""
            dep_calls.append(tok)
            if tok == "valid.jwt.sig":
                return {"sub": "auth0|123", "email": "ops@tesserak.io", "exp": int(time.time()) + 120}
            if tok == "expired.jwt.sig":
                return {"sub": "auth0|123", "email": "ops@tesserak.io", "exp": int(time.time()) - 10}
            raise HTTPException(401, "Invalid token")

        def make_req(tok: str):
            return SimpleNamespace(headers={"authorization": f"Bearer {tok}"} if tok else {})

        with patch.object(auth, "_require_auth_dependency", mock_dep), patch.object(auth, "_auth0_warmed", True):
            async def run():
                c1 = await auth.require_auth_if_configured(make_req("valid.jwt.sig"))
                c2 = await auth.require_auth_if_configured(make_req("valid.jwt.sig"))
                self.assertEqual(c1["email"], "ops@tesserak.io")
                self.assertEqual(c2["email"], "ops@tesserak.io")
                self.assertEqual(dep_calls.count("valid.jwt.sig"), 1)

                with self.assertRaises(HTTPException):
                    await auth.require_auth_if_configured(make_req("tampered.jwt.sig"))
                self.assertEqual(dep_calls.count("tampered.jwt.sig"), 1)

                await auth.require_auth_if_configured(make_req("expired.jwt.sig"))
                await auth.require_auth_if_configured(make_req("expired.jwt.sig"))
                self.assertEqual(dep_calls.count("expired.jwt.sig"), 2)

            asyncio.run(run())

    def test_kinds_summary_and_options_caches_with_refresh_bypass(self):
        call_log = []
        orig_api_request = self.access.api_request

        async def tracked_request(method, path, **kwargs):
            call_log.append((method, path))
            return await orig_api_request(method, path, **kwargs)

        self.access.api_request = tracked_request
        k1 = self.client.get(f"{self.base}/kinds")
        self.assertEqual(k1.status_code, 200)
        count_after_k1 = len(call_log)
        k2 = self.client.get(f"{self.base}/kinds")
        self.assertEqual(k2.status_code, 200)
        self.assertEqual(len(call_log), count_after_k1)
        k3 = self.client.get(f"{self.base}/kinds?refresh=true")
        self.assertEqual(k3.status_code, 200)
        self.assertGreater(len(call_log), count_after_k1)

        s1 = self.client.get(f"{self.base}/summary")
        self.assertEqual(s1.status_code, 200)
        count_after_s1 = len(call_log)
        # /summary should fetch /api/v1/nodes once (no duplicate node list round-trip)
        self.assertEqual(sum(1 for _, p in call_log if p == "/api/v1/nodes"), 1)
        s2 = self.client.get(f"{self.base}/summary")
        self.assertEqual(s2.status_code, 200)
        self.assertEqual(len(call_log), count_after_s1)

        o1 = self.client.get(f"{self.base}/terminal/options")
        self.assertEqual(o1.status_code, 200)
        count_after_o1 = len(call_log)
        o2 = self.client.get(f"{self.base}/terminal/options")
        self.assertEqual(o2.status_code, 200)
        self.assertEqual(len(call_log), count_after_o1)
        o3 = self.client.get(f"{self.base}/terminal/options?refresh=true")
        self.assertEqual(o3.status_code, 200)
        self.assertGreater(len(call_log), count_after_o1)


if __name__ == "__main__":
    unittest.main()
