"""Acceptance & regression tests for Tesserak caching, pooling, SSE logs, ephemeral containers, WS hardening & debouncing."""
from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
import os
import tempfile
import threading
import time
from types import SimpleNamespace
from typing import Any
import unittest
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient

import auth
import cluster_access as ca
import cluster_explorer as explorer
import connections
from db import DatabaseManager
import k8s_ws
import toolbox
import toolbox_connector as tc


class FakeRedisClient:
    """Minimal async Redis test double supporting SCAN, GETDEL/eval, SET/GET/DELETE/UNLINK."""

    def __init__(self, *, fail_pop: bool = False):
        self.store: dict[str, Any] = {}
        self.fail_pop = fail_pop
        self.keys_called = False
        self.scan_called = False
        self.eval_or_getdel_called = False

    async def get(self, key: str):
        return self.store.get(key)

    async def set(self, key: str, value: Any, ex: int | float | None = None, px: int | float | None = None):
        self.store[key] = value
        return True

    async def delete(self, *keys: str):
        removed = 0
        for k in keys:
            if k in self.store:
                del self.store[k]
                removed += 1
        return removed

    async def unlink(self, *keys: str):
        return await self.delete(*keys)

    async def getdel(self, key: str):
        self.eval_or_getdel_called = True
        if self.fail_pop:
            raise ConnectionError("redis unavailable")
        return self.store.pop(key, None)

    async def eval(self, script: str, numkeys: int, *keys_and_args):
        self.eval_or_getdel_called = True
        if self.fail_pop:
            raise ConnectionError("redis unavailable")
        key = keys_and_args[0]
        return self.store.pop(key, None)

    async def keys(self, pattern: str):
        self.keys_called = True
        raise AssertionError("KEYS must never be called; use SCAN")

    async def scan_iter(self, match: str = "*", count: int = 200):
        self.scan_called = True
        prefix = match[:-1] if match.endswith("*") else match
        for k in list(self.store.keys()):
            if k.startswith(prefix):
                yield k

    def pipeline(self, transaction: bool = False):
        client = self

        class _Pipe:
            def __init__(self):
                self._ops = []

            def unlink(self, *keys: str):
                self._ops.append(("del", keys))
                return self

            def delete(self, *keys: str):
                self._ops.append(("del", keys))
                return self

            async def execute(self):
                results = []
                for _, keys in self._ops:
                    results.append(await client.delete(*keys))
                return results

        return _Pipe()


class CacheBackendTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        import cache_backend
        cache_backend.reset_cache_for_tests()

    async def asyncTearDown(self):
        import cache_backend
        cache_backend.reset_cache_for_tests()

    async def test_in_memory_missing_sentinel_ttl_lru_and_pop_once(self):
        import cache_backend

        cache = cache_backend.InMemoryCacheBackend(max_entries=3)
        # Falsy values must be distinguishable from cache misses
        for idx, falsy in enumerate(([], {}, 0, False)):
            key = f"falsy:{idx}"
            await cache.set(key, falsy, ttl_seconds=10.0)
            got = await cache.get(key)
            self.assertEqual(got, falsy)
            self.assertIs(type(got), type(falsy))

        # LRU bounded to 3: falsy:0 was evicted when falsy:3 was inserted
        self.assertIsNone(await cache.get("falsy:0"))

        # pop_once is atomic single-use
        await cache.set("ticket:1", {"sid": "abc"}, ttl_seconds=10.0)
        self.assertEqual(await cache.pop_once("ticket:1"), {"sid": "abc"})
        self.assertIsNone(await cache.pop_once("ticket:1"))

        # TTL expiration
        await cache.set("short", "val", ttl_seconds=0.05)
        self.assertEqual(await cache.get("short"), "val")
        await asyncio.sleep(0.08)
        self.assertIsNone(await cache.get("short"))

        # delete_prefix
        await cache.set("grp:a", 1, ttl_seconds=10.0)
        await cache.set("grp:b", 2, ttl_seconds=10.0)
        await cache.set("other:c", 3, ttl_seconds=10.0)
        removed = await cache.delete_prefix("grp:")
        self.assertEqual(removed, 2)
        self.assertIsNone(await cache.get("grp:a"))
        self.assertEqual(await cache.get("other:c"), 3)

    async def test_singleflight_coalesces_and_does_not_cache_exceptions(self):
        import cache_backend

        cache = cache_backend.InMemoryCacheBackend()
        calls = 0

        async def flaky_loader():
            nonlocal calls
            calls += 1
            await asyncio.sleep(0.03)
            if calls == 1:
                raise RuntimeError("boom")
            return {"ok": calls}

        # Two concurrent callers on failing loader: loader runs once, both receive RuntimeError
        results = await asyncio.gather(
            cache.singleflight("sf:1", 10.0, flaky_loader),
            cache.singleflight("sf:1", 10.0, flaky_loader),
            return_exceptions=True,
        )
        self.assertEqual(calls, 1)
        self.assertTrue(all(isinstance(r, RuntimeError) for r in results))

        # Next batch retries (exception was not cached) and coalesces onto call #2
        ok_results = await asyncio.gather(
            cache.singleflight("sf:1", 10.0, flaky_loader),
            cache.singleflight("sf:1", 10.0, flaky_loader),
        )
        self.assertEqual(calls, 2)
        self.assertEqual(ok_results, [{"ok": 2}, {"ok": 2}])
        self.assertEqual(await cache.get("sf:1"), {"ok": 2})

    async def test_redis_backend_uses_scan_and_fails_closed_on_pop_once(self):
        import cache_backend

        fake = FakeRedisClient()
        backend = cache_backend.RedisCacheBackend(fake)
        await backend.set("pref:1", {"a": 1}, ttl_seconds=30.0)
        await backend.set("pref:2", {"b": 2}, ttl_seconds=30.0)
        await backend.set("keep:3", {"c": 3}, ttl_seconds=30.0)

        removed = await backend.delete_prefix("pref:")
        self.assertEqual(removed, 2)
        self.assertTrue(fake.scan_called)
        self.assertFalse(fake.keys_called)
        self.assertEqual(await backend.get("keep:3"), {"c": 3})

        await backend.set("tkt:abc", {"user": "u1"}, ttl_seconds=25.0)
        self.assertEqual(await backend.pop_once("tkt:abc"), {"user": "u1"})
        self.assertIsNone(await backend.pop_once("tkt:abc"))
        self.assertTrue(fake.eval_or_getdel_called)

        # Fail-closed pop_once when Redis errors (must return None, never fall back)
        failing = FakeRedisClient(fail_pop=True)
        failing.store["tkt:live"] = '{"user":"u1"}'
        failing_backend = cache_backend.RedisCacheBackend(failing)
        self.assertIsNone(await failing_backend.pop_once("tkt:live"))


class ConnectionAndBotoPoolTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db_mgr = DatabaseManager(f"sqlite:///{os.path.join(self.tmp.name, 'pool.db')}")
        self.db_mgr.init_schema()
        connections._ACCOUNT_CONN_CACHE.clear()
        self.mgr1 = connections.ConnectionManager(db=self.db_mgr)
        self.mgr2 = connections.ConnectionManager(db=self.db_mgr)

    async def asyncTearDown(self):
        connections._ACCOUNT_CONN_CACHE.clear()
        self.db_mgr.engine.dispose()
        self.tmp.cleanup()

    async def test_account_conn_cache_is_in_memory_only_and_invalidates_across_managers(self):
        import cache_backend

        cache_backend.reset_cache_for_tests()
        fake_sts = MagicMock()
        fake_sts.get_caller_identity.return_value = {"Account": "111111111111"}

        with patch("boto3.client", return_value=fake_sts):
            created = await self.mgr1.create_connection(
                connections.ConnectionBase(
                    accessKey="AKIAPOOL000000000001",
                    secretKey="super-secret-value-1",
                    region="us-east-1",
                    accountName="acct-1",
                ),
                "ops@tesserak.io",
            )
            # First lookup populates _ACCOUNT_CONN_CACHE
            c1 = await self.mgr1.get_connection_for_account("ops@tesserak.io", "111111111111")
            self.assertIsNotNone(c1)
            self.assertEqual(c1.secretKey, "super-secret-value-1")

            # Second lookup via a DIFFERENT ConnectionManager on same DB engine hits cache (no DB query)
            with patch.object(self.mgr2, "list_connections", side_effect=AssertionError("DB should not be hit")):
                c2 = await self.mgr2.get_connection_for_account("ops@tesserak.io", "111111111111")
                self.assertEqual(c2.accessKey, "AKIAPOOL000000000001")

            # Secret key must never be stored in cache_backend
            mem_cache = cache_backend.get_cache()
            if hasattr(mem_cache, "_entries"):
                self.assertNotIn("super-secret-value-1", repr(mem_cache._entries))

            # Deleting via mgr1 invalidates mgr2's cached lookup too
            self.assertTrue(await self.mgr1.delete_connection(created.id))
            self.assertIsNone(await self.mgr2.get_connection_for_account("ops@tesserak.io", "111111111111"))

    async def test_per_thread_boto_pool_reuses_clients_and_rotates_on_epoch(self):
        created_clients = []

        def make_fake_boto(service, **kwargs):
            client = MagicMock()
            client.service = service
            client.kwargs = kwargs
            client.get_caller_identity.return_value = {"Account": "111111111111"}
            client.list_clusters.return_value = {"clusters": []}
            created_clients.append(client)
            return client

        with patch("boto3.client", side_effect=make_fake_boto):
            if hasattr(connections, "_clear_boto_pool_for_tests"):
                connections._clear_boto_pool_for_tests()

            # Repeated STS tests on same worker thread reuse pooled boto3 client
            def same_thread_work():
                r1 = connections.ConnectionManager._test_sts_sync("AKIA1", "SEC1", "us-east-1")
                r2 = connections.ConnectionManager._test_sts_sync("AKIA1", "SEC1", "us-east-1")
                return r1, r2

            self.assertEqual(same_thread_work(), ("111111111111", "111111111111"))
            self.assertEqual(len(created_clients), 1)
            created_clients[0].close.assert_not_called()

            # Invalidate/rotate epoch -> new boto3 client is created
            self.mgr1.invalidate_cache("AKIA1")
            same_thread_work()
            self.assertEqual(len(created_clients), 2)

            # Different thread gets its own thread-local client (thread safety)
            def other_thread():
                connections.ConnectionManager._test_sts_sync("AKIA1", "SEC1", "us-east-1")

            t = threading.Thread(target=other_thread)
            t.start()
            t.join()
            self.assertEqual(len(created_clients), 3)

    async def test_patching_boto3_client_auto_invalidates_pooled_client(self):
        first_clients = []
        second_clients = []

        def make_first(service, **kwargs):
            client = MagicMock(name="first-client")
            first_clients.append(client)
            return client

        def make_second(service, **kwargs):
            client = MagicMock(name="second-client")
            second_clients.append(client)
            return client

        with patch("boto3.client", side_effect=make_first):
            c1 = connections.get_boto_client(
                "sts", access_key="AKIAPATCH01", secret_key="SECPATCH01", region="us-east-1"
            )
            c1_again = connections.get_boto_client(
                "sts", access_key="AKIAPATCH01", secret_key="SECPATCH01", region="us-east-1"
            )
            self.assertIs(c1, c1_again)
            self.assertEqual(len(first_clients), 1)

        # Re-patching boto3.client must auto-invalidate pooled clients without _clear_boto_pool_for_tests()
        with patch("boto3.client", side_effect=make_second):
            c2 = connections.get_boto_client(
                "sts", access_key="AKIAPATCH01", secret_key="SECPATCH01", region="us-east-1"
            )
            self.assertIsNot(c2, c1)
            self.assertEqual(len(second_clients), 1)


class FakeExplorerAccess:
    mode = "connector"
    requires_ssar = False

    def __init__(self, subject="sub-user-a", access_key="AKIAUSERAAAAAAAAAAAA"):
        self.user_email = f"{subject}@tesserak.io"
        self.issuer = "urn:tesserak:connector"
        self.subject = subject
        self.principal_id = self.user_email
        self.account_id = "111111111111"
        self.region = "us-east-1"
        self.cluster_name = "demo-eks"
        self.cluster_arn = "arn:aws:eks:us-east-1:111111111111:cluster/demo-eks"
        self.namespace = None
        self.endpoint = "https://eks.example.internal"
        self.ca_sha256 = "0" * 64
        self.connection = SimpleNamespace(accessKey=access_key, secretKey="sec")
        self.expires_at = int(time.time()) + 3600
        self.calls: list[tuple[str, str, Any]] = []
        self.stream_closed = False
        self.metrics_status = 404
        self.pod_obj = {
            "apiVersion": "v1",
            "kind": "Pod",
            "metadata": {"name": "api-0", "namespace": "default", "uid": "uid-api-0"},
            "spec": {"nodeName": "node-a", "containers": [{"name": "app"}]},
            "status": {"phase": "Running", "containerStatuses": [{"name": "app", "ready": True}]},
        }

    async def eks_connection(self):
        return SimpleNamespace(tls=None, token="fake", expires_at=time.time() + 60)

    async def api_request(self, method, path, *, params=None, json=None, metadata_only=False, content_type="application/json", raw_body=None):
        self.calls.append((method, path, params))
        if method == "GET":
            if path == "/api/v1":
                return {
                    "groupVersion": "v1",
                    "resources": [
                        {"name": "pods", "kind": "Pod", "namespaced": True, "verbs": ["list", "get"]},
                        {"name": "nodes", "kind": "Node", "namespaced": False, "verbs": ["list", "get"]},
                    ],
                }
            if path == "/version":
                return {"gitVersion": "v1.33.13-eks"}
            if path == "/api/v1/nodes":
                return {
                    "items": [
                        {
                            "metadata": {"name": "node-a", "uid": "uid-node-a", "labels": {"node.kubernetes.io/instance-type": "t3.medium"}},
                            "spec": {"unschedulable": False},
                            "status": {
                                "capacity": {"cpu": "4", "memory": "8Gi"},
                                "allocatable": {"cpu": "4", "memory": "8Gi"},
                                "conditions": [{"type": "Ready", "status": "True"}],
                            },
                        }
                    ],
                    "metadata": {},
                }
            if path == "/api/v1/pods":
                return {"items": [self.pod_obj], "metadata": {}}
            if path == "/api/v1/namespaces/default/pods/api-0":
                return self.pod_obj
            if path == "/apis/metrics.k8s.io/v1beta1/nodes":
                raise HTTPException(self.metrics_status, "metrics not installed")
        if method == "PATCH" and path == "/api/v1/namespaces/default/pods/api-0/ephemeralcontainers":
            ephem = list((json or {}).get("spec", {}).get("ephemeralContainers") or [])
            self.pod_obj.setdefault("spec", {})["ephemeralContainers"] = ephem
            return self.pod_obj
        if method == "PATCH" and path == "/api/v1/nodes/node-a":
            return {"metadata": {"name": "node-a"}, "spec": {"unschedulable": bool(json["spec"]["unschedulable"])}}
        if method == "DELETE":
            return {"status": "Success"}
        raise HTTPException(404, f"Unmocked {method} {path}")

    @asynccontextmanager
    async def stream_log(self, path: str, *, params=None):
        self.calls.append(("STREAM", path, params))
        if getattr(self, "stream_error", None):
            raise self.stream_error

        async def _lines():
            try:
                yield "2026-12-05T17:00:00Z hello\n"
                yield "2026-12-05T17:00:01Z world\n"
            finally:
                self.stream_closed = True

        yield _lines()


class ExplorerPerfAndIsolationTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        import cache_backend
        cache_backend.reset_cache_for_tests()
        self.tmp = tempfile.TemporaryDirectory()
        self.db_mgr = DatabaseManager(f"sqlite:///{os.path.join(self.tmp.name, 'exp.db')}")
        self.db_mgr.init_schema()
        patch.object(explorer, "get_db", return_value=self.db_mgr).start()
        patch.object(ca, "get_db", return_value=self.db_mgr).start()
        explorer._SUMMARY_CACHE.clear()
        explorer._CONNECTOR_KINDS_CACHE.clear()
        explorer._CONNECTOR_NODE_CACHE.clear()
        self.access = FakeExplorerAccess()
        self.app = FastAPI()
        self.app.include_router(ca.router)
        self.app.include_router(explorer.router)
        self.app.dependency_overrides[explorer.get_cluster_access] = lambda: self.access
        self.client = httpx.AsyncClient(transport=httpx.ASGITransport(app=self.app), base_url="http://test")
        self.base = "/api/kubernetes/111111111111/us-east-1/demo-eks"

    async def asyncTearDown(self):
        await self.client.aclose()
        patch.stopall()
        self.db_mgr.engine.dispose()
        self.tmp.cleanup()
        import cache_backend
        cache_backend.reset_cache_for_tests()

    async def test_discovery_list_cache_q_filter_and_cross_user_iam_isolation(self):
        # 1st click: discovery + list = 2 calls
        r1 = await self.client.get(f"{self.base}/resources/core/v1/pods", params={"limit": 500})
        self.assertEqual(r1.status_code, 200, r1.text)
        self.assertEqual(len(self.access.calls), 2)

        # Sibling resource (nodes) reuses GVR discovery cache -> 1 call only
        self.access.calls.clear()
        r_nodes = await self.client.get(f"{self.base}/resources/core/v1/nodes", params={"limit": 200})
        self.assertEqual(r_nodes.status_code, 200)
        self.assertEqual(self.access.calls, [("GET", "/api/v1/nodes", {"limit": 200})])

        # Warm pods click with server-side q filter hits 10s list cache -> 0 upstream calls
        self.access.calls.clear()
        r2 = await self.client.get(f"{self.base}/resources/core/v1/pods", params={"limit": 500, "q": "api-0"})
        self.assertEqual(r2.status_code, 200)
        self.assertEqual(len(r2.json()["items"]), 1)
        self.assertEqual(self.access.calls, [])

        r_miss = await self.client.get(f"{self.base}/resources/core/v1/pods", params={"limit": 500, "q": "nomatch"})
        self.assertEqual(r_miss.status_code, 200)
        self.assertEqual(r_miss.json()["items"], [])

        # Different IAM key on same cluster -> isolated cache scope, must NOT share user A's cached list
        self.access = FakeExplorerAccess(subject="sub-user-b", access_key="AKIAUSERBBBBBBBBBBBB")
        r_other = await self.client.get(f"{self.base}/resources/core/v1/pods", params={"limit": 500})
        self.assertEqual(r_other.status_code, 200)
        self.assertEqual(len(self.access.calls), 2)

        # Cordon invalidates cluster list/summary cache
        self.access.calls.clear()
        cordon = await self.client.patch(f"{self.base}/nodes/node-a/cordon", json={"unschedulable": True})
        self.assertEqual(cordon.status_code, 200)
        self.assertEqual(len(self.access.calls), 1)
        self.access.calls.clear()
        r_after_cordon = await self.client.get(f"{self.base}/resources/core/v1/pods", params={"limit": 500})
        self.assertEqual(r_after_cordon.status_code, 200)
        self.assertEqual(self.access.calls, [("GET", "/api/v1/pods", {"limit": 500})])  # GVR cached, list re-fetched

    async def test_enrolled_mode_never_bypasses_discovery_or_list_cache(self):
        enrolled_calls = []

        class FakeEnrolledAccess:
            mode = "enrolled"
            subject = "enrolled-op"
            cluster_arn = "arn:aws:eks:us-east-1:111111111111:cluster/demo-eks"
            namespace = None

            async def api_request(self, method, path, *, params=None, json=None, metadata_only=False):
                enrolled_calls.append(path)
                if path == "/api/v1":
                    return {
                        "groupVersion": "v1",
                        "resources": [{"name": "pods", "kind": "Pod", "namespaced": True, "verbs": ["list", "get"]}],
                    }
                if path == "/api/v1/pods":
                    return {"items": [], "metadata": {}}
                raise HTTPException(404, path)

        self.app.dependency_overrides[explorer.get_cluster_access] = lambda: FakeEnrolledAccess()
        await self.client.get(f"{self.base}/resources/core/v1/pods")
        await self.client.get(f"{self.base}/resources/core/v1/pods")
        # Both requests must hit /api/v1 AND /api/v1/pods (zero caching bypass in enrolled mode)
        self.assertEqual(enrolled_calls, ["/api/v1", "/api/v1/pods", "/api/v1", "/api/v1/pods"])

    async def test_metrics_404_negative_cache_and_refresh_bypass(self):
        # 1st summary fetches metrics -> 404 cached for 120s
        s1 = await self.client.get(f"{self.base}/summary")
        self.assertEqual(s1.status_code, 200)
        self.assertEqual(s1.json()["availability"]["metrics"], "not_served")
        self.assertEqual(sum(1 for _, p, _ in self.access.calls if p == "/apis/metrics.k8s.io/v1beta1/nodes"), 1)

        # Clear ONLY summary cache -> next summary must NOT hit /apis/metrics.k8s.io/v1beta1/nodes again
        explorer._SUMMARY_CACHE.clear()
        self.access.calls.clear()
        s2 = await self.client.get(f"{self.base}/summary")
        self.assertEqual(s2.status_code, 200)
        self.assertEqual(s2.json()["availability"]["metrics"], "not_served")
        self.assertEqual(sum(1 for _, p, _ in self.access.calls if p == "/apis/metrics.k8s.io/v1beta1/nodes"), 0)

        # Explicit refresh=true bypasses negative cache
        self.access.calls.clear()
        s3 = await self.client.get(f"{self.base}/summary", params={"refresh": "true"})
        self.assertEqual(s3.status_code, 200)
        self.assertEqual(sum(1 for _, p, _ in self.access.calls if p == "/apis/metrics.k8s.io/v1beta1/nodes"), 1)

    async def test_fleet_summary_version_is_the_api_server_gitVersion(self):
        """`version` on a fleet row is the Kubernetes API's gitVersion, which answers
        for the API SERVER — so it is the control plane version, not the kubelet's
        (cluster_explorer.py:1469).

        This matters because the upgrade button compares it against the EKS catalog.
        It arrives in two forms depending on whether a summary could be read: the
        precise "v1.37.1-eks-91f89a9" from /version, or the coarse "1.37" from the
        describe_cluster fallback. Both are the control plane, and a caller reducing
        them the same way sees the same answer.

        A field named controlPlaneVersion was added here and removed the same day.
        It duplicated `version`, because whoever added it — me, twice — had assumed
        `version` was the kubelet's. It was not. Verified live 2026-12-14: nodes on
        v1.36.7-eks-8ea3626 while the fleet row reported v1.37.1-eks-91f89a9.
        """
        clusters = [
            {"accountId": "111111111111", "region": "us-east-1", "name": "lagging",
             "accessMode": "admin", "namespace": None, "status": "ACTIVE",
             "version": "1.37"},
        ]

        async def fake_summary(refresh=False, access=None):
            return {"version": "v1.37.1-eks-91f89a9", "health": "warning"}

        with patch.object(ca, "_connector_identity",
                          AsyncMock(return_value=("ops@tesserak.io", int(time.time()) + 3600,
                                                 "urn:tesserak:connector"))), \
             patch.object(ca, "_list_connector_clusters", AsyncMock(return_value=clusters)), \
             patch.object(explorer, "build_connector_cluster_access",
                          AsyncMock(return_value=self.access)), \
             patch.object(explorer, "cluster_summary", fake_summary):
            res = await self.client.get("/api/kubernetes/fleet-summary")
            self.assertEqual(res.status_code, 200, res.text)
            row = res.json()["clusters"][0]
            # The summary's wins when one exists; the describe_cluster value is the
            # fallback, and both are the control plane.
            self.assertEqual(row["version"], "v1.37.1-eks-91f89a9")
            self.assertNotIn("controlPlaneVersion", row)

    async def test_fleet_summary_consolidates_and_isolates_partial_cluster_failures(self):
        clusters = [
            {"accountId": "111111111111", "region": "us-east-1", "name": "ok-cluster", "accessMode": "admin", "namespace": None, "status": "ACTIVE", "version": "v1.33"},
            {"accountId": "111111111111", "region": "us-east-1", "name": "denied-cluster", "accessMode": "admin", "namespace": None, "status": "ACTIVE", "version": "v1.33"},
        ]

        async def fake_build(user_email, issuer, account_id, region, cluster_name, exp=None):
            if cluster_name == "denied-cluster":
                raise HTTPException(403, "AccessDenied")
            return self.access

        with patch.object(ca, "_connector_identity", AsyncMock(return_value=("ops@tesserak.io", int(time.time()) + 3600, "urn:tesserak:connector"))), \
             patch.object(ca, "_list_connector_clusters", AsyncMock(return_value=clusters)), \
             patch.object(explorer, "build_connector_cluster_access", side_effect=fake_build):
            res = await self.client.get("/api/kubernetes/fleet-summary")
            self.assertEqual(res.status_code, 200, res.text)
            self.assertIn("no-store", res.headers["cache-control"])
            body = res.json()
            by_name = {c["name"]: c for c in body["clusters"]}
            self.assertIsNotNone(by_name["ok-cluster"]["summary"])
            self.assertIsNone(by_name["ok-cluster"]["summaryError"])
            self.assertIsNone(by_name["denied-cluster"]["summary"])
            self.assertIn("403", by_name["denied-cluster"]["summaryError"])

    async def test_sse_pod_logs_stream_and_prestream_error_propagation(self):
        res = await self.client.get(
            f"{self.base}/logs/stream",
            params={"namespace": "default", "pod": "api-0", "container": "app", "tail": 50},
        )
        self.assertEqual(res.status_code, 200)
        self.assertIn("text/event-stream", res.headers["content-type"])
        self.assertIn("no-store", res.headers["cache-control"])
        self.assertEqual(res.headers.get("x-accel-buffering"), "no")
        self.assertIn("event: log", res.text)
        self.assertIn("2026-12-05T17:00:00Z hello", res.text)
        self.assertIn("event: end", res.text)
        self.assertTrue(self.access.stream_closed)

        # Pre-stream 403 must propagate as HTTP 403, not 200 StreamingResponse
        self.access.stream_error = HTTPException(403, "Forbidden log access")
        err_res = await self.client.get(
            f"{self.base}/logs/stream",
            params={"namespace": "default", "pod": "api-0", "container": "app"},
        )
        self.assertEqual(err_res.status_code, 403)

    async def test_ephemeral_debug_container_validation_and_patch(self):
        # Invalid image rejected with 422
        bad_img = await self.client.post(
            f"{self.base}/pods/default/api-0/ephemeral-containers",
            json={"image": "bad;rm -rf /", "targetContainer": "app"},
        )
        self.assertEqual(bad_img.status_code, 422)

        # Control chars in command rejected with 422
        bad_cmd = await self.client.post(
            f"{self.base}/pods/default/api-0/ephemeral-containers",
            json={"image": "busybox:latest", "command": ["sh\x00"]},
        )
        self.assertEqual(bad_cmd.status_code, 422)

        # Valid request patches /ephemeralcontainers
        ok = await self.client.post(
            f"{self.base}/pods/default/api-0/ephemeral-containers",
            json={
                "image": "quay.io/devtron/ubuntu-k8s-utils:latest",
                "targetContainer": "app",
                "namePrefix": "debugger",
                "command": ["sh"],
            },
        )
        self.assertEqual(ok.status_code, 200, ok.text)
        data = ok.json()
        self.assertTrue(data["name"].startswith("debugger-"))
        self.assertEqual(data["image"], "quay.io/devtron/ubuntu-k8s-utils:latest")
        self.assertEqual(data["targetContainerName"], "app")
        self.assertTrue(any(p == "/api/v1/namespaces/default/pods/api-0/ephemeralcontainers" and m == "PATCH" for m, p, _ in self.access.calls))

    async def test_exec_ticket_single_use_and_background_refresher_skips_enrolled_mode(self):
        import cache_backend
        from starlette.websockets import WebSocketDisconnect

        # Ticket 1: exec-ticket single-use via cache_backend.pop_once
        tkt1_res = await self.client.post(f"{self.base}/pods/default/api-0/exec-ticket", params={"shell": "bash"})
        self.assertEqual(tkt1_res.status_code, 200)
        ticket1 = tkt1_res.json()["ticket"]
        payload = await cache_backend.get_cache().pop_once(f"exec_ticket:{ticket1}")
        self.assertIsNotNone(payload)
        self.assertEqual(payload["shell"], "bash")
        self.assertIsNone(await cache_backend.get_cache().pop_once(f"exec_ticket:{ticket1}"))

        # Ticket 2: websocket attach consumes ticket once; replay closes with 1008
        tkt2_res = await self.client.post(f"{self.base}/pods/default/api-0/exec-ticket", params={"shell": "sh"})
        self.assertEqual(tkt2_res.status_code, 200)
        ticket2 = tkt2_res.json()["ticket"]

        async def fake_relay(ws, **kwargs):
            await ws.accept(subprotocol="tesserak.terminal.v1")
            await ws.close(code=1000)

        with patch.object(explorer, "build_connector_cluster_access", AsyncMock(return_value=self.access)), \
             patch.object(explorer, "relay_k8s_exec", AsyncMock(side_effect=fake_relay)) as mock_relay:
            sync_client = TestClient(self.app)
            with sync_client.websocket_connect(
                f"{self.base}/pods/default/api-0/exec",
                subprotocols=["tesserak.terminal.v1", f"ticket.{ticket2}"],
            ):
                pass
            self.assertEqual(mock_relay.call_count, 1)

            with self.assertRaises(WebSocketDisconnect) as ws_err:
                with sync_client.websocket_connect(
                    f"{self.base}/pods/default/api-0/exec",
                    subprotocols=["tesserak.terminal.v1", f"ticket.{ticket2}"],
                ):
                    pass
            self.assertEqual(ws_err.exception.code, 1008)
            self.assertEqual(mock_relay.call_count, 1)

        # Enrolled mode skips background refresher even if started
        with patch.dict(os.environ, {"TESSERAK_CLUSTER_ACCESS_FILE": "/tmp/fake_enrolled.json"}):
            if hasattr(explorer, "startup_overview_refresher"):
                await explorer.startup_overview_refresher()
                task = getattr(explorer, "_OVERVIEW_REFRESHER_TASK", None)
                self.assertIsNone(task)
                if hasattr(explorer, "shutdown_overview_refresher"):
                    await explorer.shutdown_overview_refresher()

    async def test_connector_stream_log_timeout_and_prestream_http_error(self):
        # Generate real self-signed cert for ConnectorClusterAccess
        from benchmark_workspace import _generate_test_ca_b64

        ca_b64 = _generate_test_ca_b64()
        access = ca.ConnectorClusterAccess(
            user_email="ops@tesserak.io",
            issuer="urn:tesserak:connector",
            account_id="111111111111",
            region="us-east-1",
            cluster_name="demo-eks",
            cluster_info={
                "arn": "arn:aws:eks:us-east-1:111111111111:cluster/demo-eks",
                "endpoint": "https://demo.us-east-1.eks.amazonaws.com",
                "certificateAuthority": {"data": ca_b64},
            },
            connection=SimpleNamespace(accessKey="AKIASTREAM", secretKey="SECSTREAM"),
            expires_at=int(time.time()) + 3600,
        )

        captured_timeouts = []

        class _ErrResp:
            status_code = 403

            async def aread(self):
                return b'{"message":"Forbidden by RBAC"}'

        class _FakeClient:
            def __init__(self, *args, **kwargs):
                captured_timeouts.append(kwargs.get("timeout"))

            async def __aenter__(self):
                return self

            async def __aexit__(self, *args):
                return None

            @asynccontextmanager
            async def stream(self, method, url, **kwargs):
                yield _ErrResp()

        fake_httpx = SimpleNamespace(
            Timeout=httpx.Timeout,
            Limits=httpx.Limits,
            TimeoutException=httpx.TimeoutException,
            HTTPError=httpx.HTTPError,
            AsyncClient=_FakeClient,
        )
        with patch.object(ca, "httpx", fake_httpx):
            with self.assertRaises(HTTPException) as ctx:
                async with access.stream_log("/api/v1/namespaces/default/pods/api-0/log", params={"follow": "true"}):
                    pass
            self.assertEqual(ctx.exception.status_code, 403)
            self.assertTrue(captured_timeouts)
            self.assertIsNone(captured_timeouts[0].read)


class WsAndDebouncingTests(unittest.IsolatedAsyncioTestCase):
    async def test_relay_k8s_exec_keepalive_shell_exited_and_on_disconnect(self):
        sent_frames: list[dict] = []
        closed_codes: list[int] = []
        disconnected = {"called": False}

        class FakeClientWs:
            async def accept(self, subprotocol=None):
                return None

            async def receive(self):
                await asyncio.sleep(0.05)
                return {"type": "websocket.disconnect"}

            async def send_json(self, payload: dict):
                sent_frames.append(payload)

            async def close(self, code: int = 1000):
                closed_codes.append(code)

        class FakeUpstreamWs:
            def __init__(self):
                self._frames = [
                    b"\x01hello\n",
                    b'\x03{"metadata":{},"status":"Success"}',
                ]

            def __aiter__(self):
                return self

            async def __anext__(self):
                if not self._frames:
                    raise StopAsyncIteration
                return self._frames.pop(0)

            async def send(self, data: bytes):
                return None

        connect_kwargs = {}

        @asynccontextmanager
        async def fake_ws_connect(url, **kwargs):
            connect_kwargs.update(kwargs)
            yield FakeUpstreamWs()

        with patch.object(k8s_ws, "ws_connect", side_effect=fake_ws_connect):
            await k8s_ws.relay_k8s_exec(
                FakeClientWs(),
                endpoint="https://eks.example.internal",
                tls_context=None,
                bearer_token="tok",
                namespace="default",
                pod_name="api-0",
                on_disconnect=lambda: disconnected.__setitem__("called", True),
            )

        self.assertEqual(connect_kwargs.get("ping_interval"), 20)
        self.assertEqual(connect_kwargs.get("ping_timeout"), 20)
        self.assertTrue(disconnected["called"])
        self.assertTrue(any(f.get("code") == "SHELL_EXITED" and f.get("status") == "exited" for f in sent_frames))
        self.assertEqual(closed_codes, [1000])

    async def test_toolbox_debounced_activity_not_prematurely_reaped(self):
        tmp = tempfile.TemporaryDirectory()
        db_mgr = DatabaseManager(f"sqlite:///{os.path.join(tmp.name, 'tc.db')}")
        db_mgr.init_schema()
        tc._INITIALIZED_ENGINE_ID = None
        if hasattr(tc, "_ACTIVITY_TIMESTAMPS"):
            tc._ACTIVITY_TIMESTAMPS.clear()
        if hasattr(tc, "_SESSION_SNAP_CACHE"):
            tc._SESSION_SNAP_CACHE.clear()

        try:
            with patch.object(tc, "get_db", return_value=db_mgr):
                now = time.time()
                # DB row has stale last_activity (>300s ago), simulating un-flushed debounced writes
                with tc._db_session() as db:
                    db.add(
                        tc.ConnectorSessionRecord(
                            id="sid-active-debounce",
                            user_email="ops@tesserak.io",
                            issuer="urn:tesserak:connector",
                            account_id="111111111111",
                            region="us-east-1",
                            cluster_name="demo",
                            cluster_arn="arn:aws:eks:us-east-1:111111111111:cluster/demo",
                            namespace="default",
                            image="ubuntu:latest",
                            shell="bash",
                            access_level="admin",
                            debug_mode=False,
                            pod_name="tesserak-term-abc",
                            sa_name="tesserak-term-sa-abc",
                            crb_name="tesserak-term-abc-rb",
                            status="ready",
                            created_at=now - 400,
                            last_activity=now - 350,
                            hard_deadline=now + 3000,
                            cleanup_done=False,
                        )
                    )
                    db.commit()

                # In-memory debounced activity timestamp is recent (1s ago)
                tc._ACTIVITY_TIMESTAMPS["sid-active-debounce"] = now - 1.0
                await tc._expire_idle_sessions_once()

                with tc._db_session() as db:
                    row = db.get(tc.ConnectorSessionRecord, "sid-active-debounce")
                    self.assertEqual(row.status, "ready", "Active debounced session must not be reaped prematurely")

                # Verify record_activity debouncing + on_disconnect flush + tick_status 5s cache
                fake_access = FakeExplorerAccess()
                captured_hooks = {}

                async def fake_relay(ws, **kwargs):
                    captured_hooks["on_user_input"] = kwargs.get("on_user_input")
                    captured_hooks["on_tick_check"] = kwargs.get("on_tick_check")
                    captured_hooks["on_disconnect"] = kwargs.get("on_disconnect")

                with patch.object(tc, "build_connector_cluster_access", AsyncMock(return_value=fake_access)), \
                     patch.object(tc, "relay_k8s_exec", side_effect=fake_relay):
                    with tc._db_session() as db:
                        row = db.get(tc.ConnectorSessionRecord, "sid-active-debounce")
                        row.ticket_hash = tc._digest("tkt-debounce")
                        row.ticket_exp = time.time() + 25.0
                        db.commit()

                    class _DummyWs:
                        scope = {"subprotocols": [tc.TERMINAL_SUBPROTOCOL, "ticket.tkt-debounce"]}

                        async def close(self, code=1000):
                            return None

                    await tc.connector_attach_ws("111111111111", "us-east-1", "demo", "sid-active-debounce", _DummyWs())
                    on_input = captured_hooks["on_user_input"]
                    on_tick = captured_hooks["on_tick_check"]
                    self.assertIsNotNone(on_input)
                    self.assertIsNotNone(on_tick)

                    # Multiple rapid inputs within 10s should not rewrite DB on every keystroke
                    with tc._db_session() as db:
                        row = db.get(tc.ConnectorSessionRecord, "sid-active-debounce")
                        baseline_ts = row.last_activity
                    on_input()
                    on_input()
                    with tc._db_session() as db:
                        row = db.get(tc.ConnectorSessionRecord, "sid-active-debounce")
                        self.assertEqual(row.last_activity, baseline_ts)

                    # tick_status uses _SESSION_SNAP_CACHE within 5s
                    snap1 = on_tick()
                    self.assertEqual(snap1["type"], "status")
                    self.assertIn("sid-active-debounce", tc._SESSION_SNAP_CACHE)
        finally:
            db_mgr.engine.dispose()
            tmp.cleanup()


if __name__ == "__main__":
    unittest.main()
