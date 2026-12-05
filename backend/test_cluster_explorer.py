import copy
import unittest
from unittest.mock import patch

import httpx
from fastapi import FastAPI, HTTPException

import cluster_explorer as explorer


ROOT = "/api/kubernetes/account-a/us-east-1/demo"


def page(items, token=None):
    return {"items": items, "metadata": {"continue": token or ""}}


def resource(plural, kind, namespaced=True, verbs=("list", "get")):
    return {"name": plural, "kind": kind, "namespaced": namespaced, "verbs": list(verbs)}


def obj(name, namespace="team-a", **body):
    meta = {"name": name, "uid": f"uid-{name}", "creationTimestamp": "2026-03-19T13:00:00Z"}
    if namespace:
        meta["namespace"] = namespace
    return {"metadata": meta, **body}


class FixtureAccess:
    def __init__(self):
        self.subject = "operator-a"
        self.namespace = None
        self.cluster_arn = "cluster-a"
        self.fixture = {
            "/api": {"versions": ["v1"]},
            "/apis": {"groups": []},
            "/version": {"gitVersion": "v1.32.4"},
            "/api/v1": {"groupVersion": "v1", "resources": [
                resource("pods", "Pod"), resource("pods/log", "Pod"), resource("secrets", "Secret"),
                resource("configmaps", "ConfigMap"), resource("namespaces", "Namespace", False),
                resource("nodes", "Node", False),
            ]},
        }
        self.calls = []
        self.disallow = set()

    async def api_request(self, method, path, *, params=None, json=None, metadata_only=False):
        self.calls.append((method, path, params, json, metadata_only))
        if path == "/apis/authorization.k8s.io/v1/selfsubjectaccessreviews" and method == "POST":
            attr = json["spec"]["resourceAttributes"]
            return {"status": {"allowed": (attr["resource"], attr["verb"]) not in self.disallow}}
        if method != "GET" or path not in self.fixture:
            raise AssertionError(f"Unexpected Kubernetes request: {method} {path}")
        data = self.fixture[path]
        if callable(data):
            data = data(params or {})
        if isinstance(data, HTTPException):
            raise data
        return copy.deepcopy(data)


class ExplorerTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.access = FixtureAccess()
        explorer._SUMMARY_CACHE.clear()
        app = FastAPI()
        app.include_router(explorer.router)
        app.dependency_overrides[explorer.get_cluster_access] = lambda: self.access
        self.client = httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://fixture")

    async def asyncTearDown(self):
        await self.client.aclose()
        explorer._SUMMARY_CACHE.clear()

    async def get(self, route, **params):
        return await self.client.get(ROOT + route, params=params)

    async def test_discovery_omits_subresources_denied_and_cluster_wide_kinds(self):
        self.access.namespace = "team-a"
        self.access.fixture["/apis"]["groups"] = [{"name": "example.test", "preferredVersion": {"version": "v1"},
                                                   "versions": [{"version": "v1"}, {"version": "v1beta1"}]}]
        self.access.fixture["/apis/example.test/v1"] = {
            "groupVersion": "example.test/v1", "resources": [resource("widgets", "Widget")]}
        self.access.fixture["/apis/example.test/v1beta1"] = HTTPException(503)
        self.access.disallow = {("secrets", "list"), ("secrets", "get"), ("widgets", "get")}
        response = await self.get("/kinds")
        self.assertEqual(response.status_code, 200, response.text)
        kinds = {r["resource"]: r for r in response.json()["items"]}
        self.assertEqual(set(kinds), {"pods", "configmaps", "widgets"})
        self.assertTrue(kinds["widgets"]["can_list"])
        self.assertFalse(kinds["widgets"]["can_get"])
        self.assertTrue(response.json()["partial"])
        for method, _, _, body, _ in self.access.calls:
            if method == "POST":
                self.assertEqual(body["spec"]["resourceAttributes"]["namespace"], "team-a")
        self.assertEqual((await self.get("/kinds", namespace="other")).status_code, 403)

    async def test_selected_list_uses_discovery_namespace_limit_and_opaque_cursor(self):
        self.access.namespace = "team-a"
        self.access.fixture["/api/v1/namespaces/team-a/pods"] = page([
            obj("api-0", status={"phase": "Running"}, spec={"containers": [{"name": "api"}]})], "next+==")
        result = await self.get("/resources/core/v1/pods", limit=1, continue_token="prior/+=token")
        self.assertEqual(result.status_code, 200, result.text)
        self.assertEqual(result.json()["continue_token"], "next+==")
        self.assertEqual(result.json()["items"][0]["status"], "Running")
        self.assertEqual(self.access.calls[-1][2], {"limit": 1, "continue": "prior/+=token"})
        self.assertIn("no-store", result.headers["cache-control"])
        self.assertEqual((await self.get("/resources/core/v1/nodes")).status_code, 403)
        self.assertEqual((await self.get("/resources/core/v1/pods", limit=201)).status_code, 422)
        self.assertEqual((await self.get("/resources/core/v1/unknown")).status_code, 404)
        self.assertEqual((await self.get("/resources/core/else/pods")).status_code, 422)
        self.access.fixture["/api/v1/namespaces/team-a/pods"] = page([obj("one"), obj("two")])
        self.assertEqual((await self.get("/resources/core/v1/pods", limit=1)).status_code, 502)
        self.access.fixture["/api/v1/namespaces/team-a/pods"] = page([obj("wrong", "team-b")])
        self.assertEqual((await self.get("/resources/core/v1/pods")).status_code, 502)
        self.access.fixture["/api/v1/namespaces/team-a/pods"] = HTTPException(410)
        self.assertEqual((await self.get("/resources/core/v1/pods")).status_code, 410)

    async def test_secret_configmap_and_custom_object_are_metadata_only(self):
        self.access.fixture["/apis/example.test/v1"] = {
            "groupVersion": "example.test/v1", "resources": [resource("widgets", "Widget")]}
        marker = "sensitive-fixture-value"
        for route, base, plural in (("core", "/api/v1", "secrets"), ("core", "/api/v1", "configmaps"),
                                    ("example.test", "/apis/example.test/v1", "widgets")):
            item = obj("test", data={"key": marker}, stringData={"token": marker}, spec={"token": marker},
                       status={"message": marker})
            item["metadata"].update(annotations={"innocuous": marker}, labels={"short": marker},
                                    managedFields=[{"value": marker}])
            self.access.fixture[f"{base}/namespaces/team-a/{plural}/test"] = item
            response = await self.get(f"/resources/{route}/v1/{plural}/test", namespace="team-a")
            self.assertEqual(response.status_code, 200, response.text)
            self.assertTrue(response.json()["metadata_only"])
            self.assertNotIn(marker, response.text)
            self.assertEqual(set(response.json()["manifest"]), {"apiVersion", "kind", "metadata"})
            self.assertTrue(self.access.calls[-1][-1])

    async def test_pod_drill_down_redacts_payloads_and_detects_uid_replacement(self):
        marker = "sensitive-fixture-value"
        item = obj("api-0", spec={
            "containers": [{"name": "main", "command": [marker], "env": [{"name": "API_KEY", "value": marker}]}],
            "initContainers": [{"name": "init"}], "ephemeralContainers": [{"name": "debug"}],
            "volumes": [{"secret": {"secretName": marker}}]},
            status={"conditions": [{"type": "Ready", "status": "True", "message": marker}]})
        item["metadata"]["annotations"] = {"kubectl.kubernetes.io/last-applied-configuration": marker}
        self.access.fixture["/api/v1/namespaces/team-a/pods/api-0"] = item
        path = "/resources/core/v1/pods/api-0"
        detail = await self.get(path, namespace="team-a", uid="uid-api-0")
        self.assertEqual(detail.status_code, 200, detail.text)
        self.assertEqual(detail.json()["containers"], ["main", "init", "debug"])
        self.assertFalse(detail.json()["metadata_only"])
        self.assertNotIn(marker, detail.text)
        self.assertEqual((await self.get(path, namespace="team-a", uid="uid-old")).status_code, 409)
        self.assertEqual((await self.get(path)).status_code, 422)
        self.access.fixture["/api/v1/namespaces/team-a/pods/api-0"] = HTTPException(403)
        self.assertEqual((await self.get(path, namespace="team-a")).status_code, 403)

    async def test_events_filter_by_uid_and_logs_use_independent_bounded_subresource(self):
        event = obj("warning", involvedObject={"apiVersion": "v1", "kind": "Pod", "name": "api-0",
                                               "namespace": "team-a", "uid": "uid-api-0"},
                    type="Warning", reason="FailedScheduling", message="sensitive-free-text")
        self.access.fixture["/api/v1/namespaces/team-a/events"] = page([event], "next")
        response = await self.get("/events", namespace="team-a", uid="uid-api-0", limit=8)
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()["items"][0]["involved_object"]["uid"], "uid-api-0")
        self.assertNotIn("sensitive-free-text", response.text)
        self.assertEqual(self.access.calls[-1][2], {"fieldSelector": "involvedObject.uid=uid-api-0", "limit": 8})
        self.assertEqual((await self.get("/events", namespace="team-a", uid="another")).status_code, 502)
        self.assertEqual((await self.get("/events", uid="a,b")).status_code, 422)
        log_path = "/api/v1/namespaces/team-a/pods/api-0/log"
        self.access.fixture[log_path] = "one\ntwo\n"
        params = dict(namespace="team-a", pod="api-0", container="app", previous="true", tail=2)
        logs = await self.get("/logs", **params)
        self.assertEqual(logs.status_code, 200, logs.text)
        self.assertEqual(logs.json()["text"], "one\ntwo\n")
        self.assertIn("no-store", logs.headers["cache-control"])
        self.assertEqual(self.access.calls[-1][2], {"container": "app", "previous": "true", "follow": "false",
                                                  "limitBytes": 65536, "tailLines": 2})
        self.access.fixture[log_path] = "x" * 65537
        self.assertEqual((await self.get("/logs", **params)).status_code, 502)
        self.access.fixture[log_path] = HTTPException(403)
        self.assertEqual((await self.get("/logs", **params)).status_code, 403)
        self.assertEqual((await self.get("/logs", **{**params, "tail": 1001})).status_code, 422)
        self.assertEqual((await self.get("/logs", **{**params, "pod": "../other"})).status_code, 422)

    def summary_fixtures(self):
        node = obj("node-a", None, status={"conditions": [{"type": "Ready", "status": "True"}],
                                           "capacity": {"cpu": "4", "memory": "8192Mi"},
                                           "allocatable": {"cpu": "2", "memory": "7Gi"}})
        def container(name, cpu, memory, limit, **kwargs):
            return {"name": name, "resources": {"requests": {"cpu": cpu, "memory": memory},
                                               "limits": {"cpu": limit}}, **kwargs}
        pod_spec = {"nodeName": "node-a", "overhead": {"cpu": "100m", "memory": "128Mi"},
                    "containers": [container("a", "750m", "1Gi", "2")],
                    "initContainers": [container("agent", "250m", "256Mi", "500m", restartPolicy="Always"),
                                       container("setup", "2000m", "512Mi", "3")]}
        self.access.fixture.update({
            "/api/v1/nodes": page([node]),
            "/api/v1/pods": lambda params: (page([obj("bound", spec=pod_spec, status={"phase": "Running"})], "p2")
                                            if "continue" not in params else page([
                                                obj("finished", spec=pod_spec, status={"phase": "Succeeded"}),
                                                obj("unbound", spec={**pod_spec, "nodeName": None}, status={"phase": "Pending"})])),
            "/apis/metrics.k8s.io/v1beta1/nodes": page([obj("node-a", None, usage={"cpu": "250000000n", "memory": "2Gi"})]),
        })

    async def test_summary_scheduling_effective_resources_not_capped_and_metrics_units(self):
        self.summary_fixtures()
        response = await self.get("/summary")
        self.assertEqual(response.status_code, 200, response.text)
        data = response.json()
        self.assertEqual(data["pods"], {"total": 3, "pending": 1, "failed": 0})
        self.assertEqual(data["cpu"], {"capacity": 4, "allocatable": 2, "requests": 2.35, "limits": 3.6, "usage": .25})
        self.assertEqual(data["memory"], {"capacity": 8, "allocatable": 7, "requests": 1.375, "limits": 0, "usage": 2})
        self.assertEqual(data["health"], "warning")
        self.assertFalse(data["partial"])
        self.assertEqual(data["version"], "v1.32.4")
        self.assertEqual(data["metrics_coverage"], {"expected": 1, "reporting": 1})

    async def test_missing_metrics_partial_coverage_and_real_zero_usage_are_distinct(self):
        self.summary_fixtures()
        for sample, expected, reason in ((HTTPException(404), None, "not_served"), (page([]), None, "incomplete"),
                                         (page([obj("node-a", None, usage={"cpu": "0", "memory": "0"})]), 0, "available")):
            explorer._SUMMARY_CACHE.clear()
            self.access.fixture["/apis/metrics.k8s.io/v1beta1/nodes"] = sample
            data = (await self.get("/summary")).json()
            self.assertEqual(data["cpu"]["usage"], expected)
            self.assertEqual(data["availability"]["metrics"], reason)
            self.assertEqual(data["partial"], reason != "available")
            self.assertEqual(data["cpu"]["requests"], 2.35)

    async def test_summary_cached_only_with_current_permissions_and_isolated_cluster(self):
        self.summary_fixtures()
        original = (await self.get("/summary")).json()
        self.access.calls.clear()
        cached = (await self.get("/summary")).json()
        self.assertEqual(cached["observed_at"], original["observed_at"])
        self.assertNotIn("/api/v1/pods", [c[1] for c in self.access.calls])
        self.assertIn("/apis/authorization.k8s.io/v1/selfsubjectaccessreviews", [c[1] for c in self.access.calls])
        self.access.disallow.add(("pods", "list"))
        self.access.fixture["/api/v1/pods"] = HTTPException(403)
        denied = (await self.get("/summary")).json()
        self.assertIsNone(denied["pods"])
        self.assertIsNone(denied["cpu"]["requests"])
        self.assertEqual(denied["availability"]["pods"], "forbidden")
        self.access.calls.clear()
        self.access.cluster_arn = "cluster-in-account-b"
        await self.get("/summary")
        self.assertIn("/api/v1/nodes", [c[1] for c in self.access.calls])
        self.access.calls.clear()
        self.access.subject = "another-user"
        await self.get("/summary")
        self.assertIn("/api/v1/nodes", [c[1] for c in self.access.calls])

    async def test_namespace_scope_and_page_budget_never_show_truncated_totals(self):
        self.access.namespace = "team-a"
        self.access.fixture["/api/v1/namespaces/team-a/pods"] = page([obj("a", status={"phase": "Running"})], "more")
        with patch.object(explorer, "_SUMMARY_PAGES", 1):
            data = (await self.get("/summary")).json()
        self.assertEqual(data["health"], "unknown")
        self.assertIsNone(data["nodes"])
        self.assertIsNone(data["pods"])
        self.assertIsNone(data["cpu"]["requests"])
        self.assertEqual(data["availability"]["nodes"], "namespace_scope")
        self.assertEqual(data["availability"]["pods"], "collection_limit")
        self.assertEqual({c[1] for c in self.access.calls}, {"/api/v1/namespaces/team-a/pods", "/version"})

    def test_quantity_forms_and_pod_level_resources(self):
        self.assertEqual(explorer._quantity("1e3"), 1000)
        self.assertEqual(explorer._quantity("2M"), 2000000)
        self.assertEqual(explorer._quantity("2Mi"), 2097152)
        with self.assertRaises(ValueError):
            explorer._quantity("inf")
        spec = {"containers": [{"resources": {"limits": {"cpu": "3"}}}], "resources": {"requests": {"cpu": "2"}},
                "overhead": {"cpu": "50m"}}
        self.assertEqual(float(explorer._effective(spec, "requests", "cpu")), 2.05)
        self.assertEqual(float(explorer._effective(spec, "limits", "cpu")), 3.05)
        del spec["resources"]
        self.assertEqual(float(explorer._effective(spec, "requests", "cpu")), 3.05)
