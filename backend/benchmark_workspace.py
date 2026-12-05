"""Deterministic FastAPI ASGI benchmark harness for Tesserak Kubernetes Workspace.

Measures before/after latency (P50/P95 ms), HTTP request counts, and upstream
EKS/AWS API call counts across four scenarios using simulated upstream delays:
  1. Fleet load (N=5 clusters): /fleet-summary (when present) vs /clusters + N x /summary
  2. Resource Browser list clicks: GVR discovery + list cold & warm latency/calls
  3. Pod logs: GET /logs polling (3 polls over 10s window) vs GET /logs/stream SSE TTFT
  4. Metrics 404 negative cache: upstream /apis/metrics.k8s.io/v1beta1/nodes calls

Works cleanly against both the untouched pre-edit codebase (auto-detecting 404 on
/fleet-summary and /logs/stream and falling back to legacy paths) and post-edit code.

Usage:
  .venv/bin/python benchmark_workspace.py
  .venv/bin/python benchmark_workspace.py --mode after --markdown /path/to/report.md
"""
from __future__ import annotations

import argparse
import asyncio
import base64
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
import json
import math
import os
from pathlib import Path
import statistics
import sys
import tempfile
import time
from types import SimpleNamespace
from typing import Any, Optional
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.x509.oid import NameOID
import httpx


BENCH_USER_EMAIL = "bench@tesserak.io"
BENCH_ACCOUNT_ID = "111111111111"
BENCH_REGION = "us-east-1"


def _percentile(values: list[float], pct: float) -> float:
    if not values:
        return 0.0
    ordered = sorted(values)
    idx = (len(ordered) - 1) * (pct / 100.0)
    lo = math.floor(idx)
    hi = math.ceil(idx)
    if lo == hi:
        return round(ordered[lo], 2)
    frac = idx - lo
    return round(ordered[lo] + (ordered[hi] - ordered[lo]) * frac, 2)


def _stats(samples_ms: list[float]) -> dict[str, float]:
    return {
        "min_ms": round(min(samples_ms), 2) if samples_ms else 0.0,
        "p50_ms": _percentile(samples_ms, 50.0),
        "p95_ms": _percentile(samples_ms, 95.0),
        "mean_ms": round(statistics.mean(samples_ms), 2) if samples_ms else 0.0,
    }


def _generate_test_ca_b64() -> str:
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    subject = issuer = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "tesserak-bench-eks-ca")])
    now = datetime.now(timezone.utc)
    cert = (
        x509.CertificateBuilder()
        .subject_name(subject)
        .issuer_name(issuer)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - timedelta(days=1))
        .not_valid_after(now + timedelta(days=30))
        .sign(key, hashes.SHA256())
    )
    pem = cert.public_bytes(serialization.Encoding.PEM)
    return base64.b64encode(pem).decode("ascii")


@dataclass
class UpstreamCounters:
    aws_sts_calls: int = 0
    aws_eks_list_calls: int = 0
    aws_eks_describe_calls: int = 0
    boto3_client_creations: int = 0
    k8s_api_calls: int = 0
    k8s_stream_calls: int = 0
    k8s_calls_by_path: dict[str, int] = field(default_factory=dict)

    def reset(self) -> None:
        self.aws_sts_calls = 0
        self.aws_eks_list_calls = 0
        self.aws_eks_describe_calls = 0
        self.boto3_client_creations = 0
        self.k8s_api_calls = 0
        self.k8s_stream_calls = 0
        self.k8s_calls_by_path.clear()

    def record_k8s(self, path: str, *, is_stream: bool = False) -> None:
        self.k8s_api_calls += 1
        if is_stream:
            self.k8s_stream_calls += 1
        self.k8s_calls_by_path[path] = self.k8s_calls_by_path.get(path, 0) + 1

    def snapshot(self) -> dict[str, Any]:
        return {
            "aws_sts_calls": self.aws_sts_calls,
            "aws_eks_list_calls": self.aws_eks_list_calls,
            "aws_eks_describe_calls": self.aws_eks_describe_calls,
            "boto3_client_creations": self.boto3_client_creations,
            "k8s_api_calls": self.k8s_api_calls,
            "k8s_stream_calls": self.k8s_stream_calls,
            "k8s_calls_by_path": dict(self.k8s_calls_by_path),
        }


def _build_fixtures(n_clusters: int) -> dict[str, Any]:
    clusters = [f"bench-eks-{i}" for i in range(n_clusters)]
    nodes = [
        {
            "metadata": {
                "name": f"ip-10-0-1-{10 + idx}.ec2.internal",
                "uid": f"node-uid-{idx}",
                "labels": {"node.kubernetes.io/instance-type": "m6i.large"},
                "creationTimestamp": "2026-12-01T00:00:00Z",
            },
            "spec": {"unschedulable": False},
            "status": {
                "capacity": {"cpu": "4", "memory": "16Gi", "pods": "58"},
                "allocatable": {"cpu": "3920m", "memory": "15Gi", "pods": "58"},
                "conditions": [{"type": "Ready", "status": "True"}],
                "nodeInfo": {"kubeletVersion": "v1.33.13-eks-9ff89a9"},
                "addresses": [{"type": "InternalIP", "address": f"10.0.1.{10 + idx}"}],
            },
        }
        for idx in range(3)
    ]
    pods = [
        {
            "metadata": {
                "name": f"api-{idx}",
                "namespace": "default" if idx < 15 else "kube-system",
                "uid": f"pod-uid-{idx}",
                "creationTimestamp": "2026-12-04T00:00:00Z",
            },
            "spec": {
                "nodeName": nodes[idx % len(nodes)]["metadata"]["name"],
                "containers": [
                    {
                        "name": "app",
                        "resources": {
                            "requests": {"cpu": "100m", "memory": "128Mi"},
                            "limits": {"cpu": "500m", "memory": "256Mi"},
                        },
                    }
                ],
            },
            "status": {
                "phase": "Running",
                "podIP": f"10.0.2.{10 + idx}",
                "containerStatuses": [{"name": "app", "ready": True, "restartCount": 0}],
            },
        }
        for idx in range(20)
    ]
    return {
        "clusters": clusters,
        "nodes": nodes,
        "pods": pods,
        "api_v1": {
            "groupVersion": "v1",
            "resources": [
                {"name": "namespaces", "kind": "Namespace", "namespaced": False, "verbs": ["list", "get"]},
                {"name": "nodes", "kind": "Node", "namespaced": False, "verbs": ["list", "get"]},
                {"name": "pods", "kind": "Pod", "namespaced": True, "verbs": ["list", "get"]},
                {"name": "events", "kind": "Event", "namespaced": True, "verbs": ["list", "get"]},
                {"name": "configmaps", "kind": "ConfigMap", "namespaced": True, "verbs": ["list", "get"]},
                {"name": "secrets", "kind": "Secret", "namespaced": True, "verbs": ["list", "get"]},
            ],
        },
        "namespaces": {
            "items": [
                {"metadata": {"name": "default", "uid": "ns-default", "creationTimestamp": "2026-12-01T00:00:00Z"}, "status": {"phase": "Active"}},
                {"metadata": {"name": "kube-system", "uid": "ns-ks", "creationTimestamp": "2026-12-01T00:00:00Z"}, "status": {"phase": "Active"}},
            ],
            "metadata": {},
        },
    }


class _FakeUpstreamResponse:
    def __init__(self, status_code: int, body_bytes: bytes, *, stream_lines: Optional[list[bytes]] = None, stream_gap_s: float = 0.0):
        self.status_code = status_code
        self._body = body_bytes
        self._stream_lines = stream_lines
        self._stream_gap_s = stream_gap_s
        self.headers = {"content-type": "text/plain" if stream_lines is not None else "application/json"}

    async def aread(self) -> bytes:
        return self._body

    async def aiter_bytes(self, chunk_size: Optional[int] = None):
        if self._stream_lines is not None:
            for idx, line in enumerate(self._stream_lines):
                if idx > 0 and self._stream_gap_s > 0:
                    await asyncio.sleep(self._stream_gap_s)
                yield line
            return
        if self._body:
            yield self._body

    async def aiter_lines(self):
        if self._stream_lines is not None:
            for idx, line in enumerate(self._stream_lines):
                if idx > 0 and self._stream_gap_s > 0:
                    await asyncio.sleep(self._stream_gap_s)
                yield line.decode("utf-8", errors="replace").rstrip("\n")
            return
        for line in self._body.decode("utf-8", errors="replace").splitlines():
            yield line

    async def aiter_raw(self):
        async for chunk in self.aiter_bytes():
            yield chunk

    async def aclose(self) -> None:
        return None


class _FakeUpstreamHttpxClient:
    def __init__(self, fixtures: dict[str, Any], counters: UpstreamCounters, eks_latency_s: float):
        self._fixtures = fixtures
        self._counters = counters
        self._eks_latency_s = eks_latency_s
        self.is_closed = False

    async def aclose(self) -> None:
        self.is_closed = True

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc, tb):
        await self.aclose()

    def _build_response(self, method: str, url: str) -> _FakeUpstreamResponse:
        parsed = urlsplit(url)
        path = parsed.path
        qs = parse_qs(parsed.query)
        is_follow_stream = path.endswith("/log") and qs.get("follow", ["false"])[0].lower() == "true"
        self._counters.record_k8s(path, is_stream=is_follow_stream)

        if path == "/version":
            return _FakeUpstreamResponse(200, json.dumps({"gitVersion": "v1.33.13-eks-9ff89a9"}).encode("utf-8"))
        if path == "/api":
            return _FakeUpstreamResponse(200, json.dumps({"versions": ["v1"]}).encode("utf-8"))
        if path == "/apis":
            return _FakeUpstreamResponse(200, json.dumps({"groups": []}).encode("utf-8"))
        if path == "/api/v1":
            return _FakeUpstreamResponse(200, json.dumps(self._fixtures["api_v1"]).encode("utf-8"))
        if path == "/api/v1/nodes":
            return _FakeUpstreamResponse(200, json.dumps({"items": self._fixtures["nodes"], "metadata": {}}).encode("utf-8"))
        if path == "/api/v1/namespaces":
            return _FakeUpstreamResponse(200, json.dumps(self._fixtures["namespaces"]).encode("utf-8"))
        if path == "/api/v1/pods":
            return _FakeUpstreamResponse(200, json.dumps({"items": self._fixtures["pods"], "metadata": {}}).encode("utf-8"))
        if path == "/api/v1/namespaces/default/pods":
            default_pods = [p for p in self._fixtures["pods"] if p["metadata"]["namespace"] == "default"]
            return _FakeUpstreamResponse(200, json.dumps({"items": default_pods, "metadata": {}}).encode("utf-8"))
        if path == "/apis/metrics.k8s.io/v1beta1/nodes":
            err = {"kind": "Status", "status": "Failure", "message": "the server could not find the requested resource", "code": 404}
            return _FakeUpstreamResponse(404, json.dumps(err).encode("utf-8"))
        if path.endswith("/log"):
            lines = [f"2026-12-05T17:00:0{i}Z [bench] api-0 log line {i}\n".encode("utf-8") for i in range(5)]
            if is_follow_stream:
                return _FakeUpstreamResponse(200, b"", stream_lines=lines, stream_gap_s=0.015)
            return _FakeUpstreamResponse(200, b"".join(lines[:3]))
        return _FakeUpstreamResponse(404, json.dumps({"message": f"Unmocked path: {path}"}).encode("utf-8"))

    @asynccontextmanager
    async def stream(self, method: str, url: str, **kwargs):
        await asyncio.sleep(self._eks_latency_s)
        yield self._build_response(method, url)

    async def request(self, method: str, url: str, **kwargs):
        await asyncio.sleep(self._eks_latency_s)
        return self._build_response(method, url)

    async def get(self, url: str, **kwargs):
        return await self.request("GET", url, **kwargs)


def _make_httpx_proxy(fixtures: dict[str, Any], counters: UpstreamCounters, eks_latency_s: float) -> Any:
    return SimpleNamespace(
        Timeout=httpx.Timeout,
        Limits=httpx.Limits,
        TimeoutException=httpx.TimeoutException,
        HTTPError=httpx.HTTPError,
        AsyncClient=lambda *args, **kwargs: _FakeUpstreamHttpxClient(fixtures, counters, eks_latency_s),
    )


def _reset_caches(ca, explorer, connections, db_mgr) -> None:
    ca._FLEET_CACHE.clear()
    ca._DESCRIBE_CACHE.clear()
    ca._CONNECTOR_HTTP_CLIENTS.clear()
    ca._CONNECTOR_MANAGER.invalidate_cache()
    if hasattr(connections, "_ACCOUNT_CONN_CACHE"):
        connections._ACCOUNT_CONN_CACHE.clear()
    if hasattr(connections, "_clear_boto_pool_for_tests"):
        connections._clear_boto_pool_for_tests()
    explorer._SUMMARY_CACHE.clear()
    explorer._CONNECTOR_KINDS_CACHE.clear()
    explorer._CONNECTOR_NODE_CACHE.clear()
    try:
        import cache_backend
        cache_backend.reset_cache_for_tests()
    except ImportError:
        pass
    try:
        with db_mgr.session_scope() as session:
            session.query(db_mgr_record_cls(db_mgr)).delete()
    except Exception:
        pass


def db_mgr_record_cls(db_mgr):
    from db import MetadataCacheRecord
    return MetadataCacheRecord


def _clear_summary_only(explorer, db_mgr) -> None:
    explorer._SUMMARY_CACHE.clear()
    try:
        from db import MetadataCacheRecord
        with db_mgr.session_scope() as session:
            session.query(MetadataCacheRecord).filter(MetadataCacheRecord.cache_key.like("k8s_summary::%")).delete()
    except Exception:
        pass


async def run_benchmark(
    *,
    mode: str,
    n_clusters: int,
    eks_latency_ms: float,
    aws_latency_ms: float,
) -> dict[str, Any]:
    eks_latency_s = eks_latency_ms / 1000.0
    aws_latency_s = aws_latency_ms / 1000.0

    with tempfile.TemporaryDirectory(prefix="tesserak_bench_") as tmp_dir:
        db_path = os.path.join(tmp_dir, "bench.db")
        os.environ["DATABASE_URL"] = f"sqlite:///{db_path}"
        os.environ.pop("TESSERAK_CLUSTER_ACCESS_FILE", None)
        os.environ["TESSERAK_DISABLE_BG_REFRESH"] = "1"
        os.environ.pop("REDIS_URL", None)

        import auth
        import cluster_access as ca
        import cluster_explorer as explorer
        import connections
        from db import get_db
        from fastapi import FastAPI
        from connections import ConnectionBase

        db_mgr = get_db()
        db_mgr.init_schema()

        # Seed a single real encrypted AWS connection in SQLite for the benchmark user.
        conn_mgr = connections.ConnectionManager(db=db_mgr)
        ca_b64 = _generate_test_ca_b64()
        fixtures = _build_fixtures(n_clusters)
        counters = UpstreamCounters()

        def fake_boto_client(service: str, **kwargs):
            counters.boto3_client_creations += 1
            if service == "sts":
                def get_caller_identity():
                    time.sleep(aws_latency_s)
                    counters.aws_sts_calls += 1
                    return {"Account": BENCH_ACCOUNT_ID}
                return SimpleNamespace(get_caller_identity=get_caller_identity, close=lambda: None)
            if service == "eks":
                def list_clusters():
                    time.sleep(aws_latency_s)
                    counters.aws_eks_list_calls += 1
                    return {"clusters": list(fixtures["clusters"])}

                def describe_cluster(name: str):
                    time.sleep(aws_latency_s)
                    counters.aws_eks_describe_calls += 1
                    return {
                        "cluster": {
                            "arn": f"arn:aws:eks:{BENCH_REGION}:{BENCH_ACCOUNT_ID}:cluster/{name}",
                            "name": name,
                            "status": "ACTIVE",
                            "version": "v1.33.13-eks-9ff89a9",
                            "endpoint": f"https://{name}.{BENCH_REGION}.eks.amazonaws.com",
                            "certificateAuthority": {"data": ca_b64},
                            "createdAt": "2026-01-01T00:00:00Z",
                        }
                    }

                return SimpleNamespace(list_clusters=list_clusters, describe_cluster=describe_cluster, close=lambda: None)
            raise AssertionError(f"Unexpected boto3 service: {service}")

        async def fake_auth(_request):
            return {
                "sub": "auth0|bench-operator",
                "email": BENCH_USER_EMAIL,
                "exp": int(time.time()) + 3600,
                "iss": "urn:tesserak:bench",
            }

        app = FastAPI()
        app.include_router(ca.router)
        app.include_router(explorer.router)
        headers = {"x-user-email": BENCH_USER_EMAIL, "authorization": "Bearer bench-token"}

        with patch.object(auth, "require_auth_if_configured", side_effect=fake_auth), \
             patch("boto3.client", side_effect=fake_boto_client), \
             patch.object(ca, "httpx", _make_httpx_proxy(fixtures, counters, eks_latency_s)):

            # Create encrypted connection row in DB
            await conn_mgr.create_connection(
                ConnectionBase(
                    accessKey="AKIABENCH00000000001",
                    secretKey="bench-secret-placeholder-not-real-0000",
                    region=BENCH_REGION,
                    accountName="bench-aws",
                ),
                BENCH_USER_EMAIL,
            )

            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app),
                base_url="http://tesserak-bench",
                headers=headers,
            ) as client:

                # Detect available endpoints
                _reset_caches(ca, explorer, connections, db_mgr)
                counters.reset()
                probe_fleet = await client.get("/api/kubernetes/fleet-summary")
                has_fleet_summary = probe_fleet.status_code == 200
                if not has_fleet_summary and probe_fleet.status_code not in (404, 405):
                    raise RuntimeError(f"Unexpected /fleet-summary probe status {probe_fleet.status_code}: {probe_fleet.text}")

                _reset_caches(ca, explorer, connections, db_mgr)
                counters.reset()
                probe_stream = await client.get(
                    f"/api/kubernetes/{BENCH_ACCOUNT_ID}/{BENCH_REGION}/{fixtures['clusters'][0]}/logs/stream",
                    params={"namespace": "default", "pod": "api-0", "container": "app", "tail": 20},
                )
                has_logs_stream = probe_stream.status_code == 200
                if not has_logs_stream and probe_stream.status_code not in (404, 405):
                    raise RuntimeError(f"Unexpected /logs/stream probe status {probe_stream.status_code}: {probe_stream.text}")

                if mode == "after" and (not has_fleet_summary or not has_logs_stream):
                    raise RuntimeError(
                        f"--mode after expected /fleet-summary and /logs/stream to exist "
                        f"(fleet_summary={has_fleet_summary}, logs_stream={has_logs_stream})"
                    )

                # --- Scenario 1: Fleet Load (N=5 clusters) ---
                async def run_fleet_once() -> int:
                    if has_fleet_summary:
                        res = await client.get("/api/kubernetes/fleet-summary")
                        assert res.status_code == 200, res.text
                        return 1
                    res_list = await client.get("/api/kubernetes/clusters")
                    assert res_list.status_code == 200, res_list.text
                    clusters_list = res_list.json()["clusters"]
                    sem = asyncio.Semaphore(3)  # Matches Capacity.tsx worker concurrency=3

                    async def fetch_one(c):
                        async with sem:
                            r = await client.get(
                                f"/api/kubernetes/{c['accountId']}/{c['region']}/{c['name']}/summary"
                            )
                            assert r.status_code == 200, r.text

                    await asyncio.gather(*(fetch_one(c) for c in clusters_list))
                    return 1 + len(clusters_list)

                fleet_cold_ms: list[float] = []
                fleet_cold_http = 0
                fleet_cold_snap: dict[str, Any] = {}
                for idx in range(5):
                    _reset_caches(ca, explorer, connections, db_mgr)
                    counters.reset()
                    t0 = time.perf_counter()
                    fleet_cold_http = await run_fleet_once()
                    fleet_cold_ms.append((time.perf_counter() - t0) * 1000.0)
                    if idx == 0:
                        fleet_cold_snap = counters.snapshot()

                # Warm fleet runs (keep caches populated from the last cold run)
                fleet_warm_ms: list[float] = []
                counters.reset()
                for _ in range(10):
                    t0 = time.perf_counter()
                    await run_fleet_once()
                    fleet_warm_ms.append((time.perf_counter() - t0) * 1000.0)
                fleet_warm_snap = counters.snapshot()

                # --- Scenario 2: Resource Browser List Clicks ---
                cluster0 = fixtures["clusters"][0]
                rb_base = f"/api/kubernetes/{BENCH_ACCOUNT_ID}/{BENCH_REGION}/{cluster0}"
                rb_cold_ms: list[float] = []
                rb_cold_snap: dict[str, Any] = {}
                for idx in range(5):
                    _reset_caches(ca, explorer, connections, db_mgr)
                    counters.reset()
                    t0 = time.perf_counter()
                    r = await client.get(f"{rb_base}/resources/core/v1/pods", params={"limit": 200})
                    assert r.status_code == 200, r.text
                    rb_cold_ms.append((time.perf_counter() - t0) * 1000.0)
                    if idx == 0:
                        rb_cold_snap = counters.snapshot()

                # Second click on a sibling core/v1 resource (nodes) -> tests GVR discovery cache
                counters.reset()
                t0 = time.perf_counter()
                r_nodes = await client.get(f"{rb_base}/resources/core/v1/nodes", params={"limit": 200})
                assert r_nodes.status_code == 200, r_nodes.text
                rb_sibling_ms = (time.perf_counter() - t0) * 1000.0
                rb_sibling_snap = counters.snapshot()

                # Warm repeated click on pods -> tests short-TTL list cache
                rb_warm_ms: list[float] = []
                counters.reset()
                for _ in range(10):
                    t0 = time.perf_counter()
                    r = await client.get(f"{rb_base}/resources/core/v1/pods", params={"limit": 200})
                    assert r.status_code == 200, r.text
                    rb_warm_ms.append((time.perf_counter() - t0) * 1000.0)
                rb_warm_snap = counters.snapshot()

                # --- Scenario 3: Pod Logs (Polling vs SSE over 10s simulated window) ---
                # Legacy polling: 5s poll interval over 10s window -> t=0s, t=5s, t=10s = 3 polls
                poll_ttft_ms: list[float] = []
                poll_window_upstream_k8s = 0
                for idx in range(5):
                    _reset_caches(ca, explorer, connections, db_mgr)
                    counters.reset()
                    # Measure 3 polls (0s, 5s, 10s) for a 10s simulated window
                    for poll_idx in range(3):
                        t0 = time.perf_counter()
                        r = await client.get(
                            f"{rb_base}/logs",
                            params={"namespace": "default", "pod": "api-0", "container": "app", "tail": 200},
                        )
                        assert r.status_code == 200, r.text
                        if poll_idx == 0:
                            poll_ttft_ms.append((time.perf_counter() - t0) * 1000.0)
                    if idx == 0:
                        poll_window_upstream_k8s = counters.k8s_api_calls

                sse_ttft_ms: list[float] = []
                sse_window_upstream_k8s: Optional[int] = None
                if has_logs_stream:
                    for idx in range(5):
                        _reset_caches(ca, explorer, connections, db_mgr)
                        counters.reset()
                        t0 = time.perf_counter()
                        first_line_ms: Optional[float] = None
                        async with client.stream(
                            "GET",
                            f"{rb_base}/logs/stream",
                            params={"namespace": "default", "pod": "api-0", "container": "app", "tail": 200},
                        ) as resp:
                            assert resp.status_code == 200
                            async for line in resp.aiter_lines():
                                if line.startswith("data:") and first_line_ms is None:
                                    first_line_ms = (time.perf_counter() - t0) * 1000.0
                                    break
                        sse_ttft_ms.append(first_line_ms if first_line_ms is not None else (time.perf_counter() - t0) * 1000.0)
                        if idx == 0:
                            sse_window_upstream_k8s = counters.k8s_api_calls

                # --- Scenario 4: Metrics 404 Negative Cache ---
                # Simulate 5 summary evaluations within 120s (e.g., after 60s summary expiry/invalidation)
                _reset_caches(ca, explorer, connections, db_mgr)
                counters.reset()
                for idx in range(5):
                    if idx > 0:
                        _clear_summary_only(explorer, db_mgr)
                    r = await client.get(f"{rb_base}/summary")
                    assert r.status_code == 200, r.text
                metrics_404_upstream_calls = counters.k8s_calls_by_path.get("/apis/metrics.k8s.io/v1beta1/nodes", 0)

        return {
            "timestamp": datetime.now(timezone.utc).isoformat(),
            "mode_requested": mode,
            "detected_capabilities": {
                "fleet_summary_endpoint": has_fleet_summary,
                "logs_stream_sse_endpoint": has_logs_stream,
                "cache_backend_module": "cache_backend" in sys.modules,
            },
            "config": {
                "n_clusters": n_clusters,
                "eks_latency_ms": eks_latency_ms,
                "aws_latency_ms": aws_latency_ms,
                "database_url": f"sqlite:///<temp>/{os.path.basename(db_path)}",
                "bg_refresh_disabled": True,
            },
            "fleet_load": {
                "strategy": "GET /api/kubernetes/fleet-summary" if has_fleet_summary else "GET /clusters + N x GET /summary (concurrency=3)",
                "http_requests_per_load": fleet_cold_http,
                "cold_latency": _stats(fleet_cold_ms),
                "cold_upstream": {
                    "k8s_api_calls": fleet_cold_snap["k8s_api_calls"],
                    "aws_sts_calls": fleet_cold_snap["aws_sts_calls"],
                    "aws_eks_list_calls": fleet_cold_snap["aws_eks_list_calls"],
                    "aws_eks_describe_calls": fleet_cold_snap["aws_eks_describe_calls"],
                    "boto3_client_creations": fleet_cold_snap["boto3_client_creations"],
                },
                "warm_latency": _stats(fleet_warm_ms),
                "warm_upstream_per_load": {
                    "k8s_api_calls": round(fleet_warm_snap["k8s_api_calls"] / 10.0, 2),
                    "aws_sts_calls": round(fleet_warm_snap["aws_sts_calls"] / 10.0, 2),
                    "aws_eks_describe_calls": round(fleet_warm_snap["aws_eks_describe_calls"] / 10.0, 2),
                },
            },
            "resource_browser_list": {
                "http_requests_per_click": 1,
                "cold_pods_click_latency": _stats(rb_cold_ms),
                "cold_pods_k8s_calls_per_click": rb_cold_snap["k8s_api_calls"],
                "cold_pods_aws_calls_per_click": rb_cold_snap["aws_sts_calls"] + rb_cold_snap["aws_eks_describe_calls"],
                "sibling_nodes_click_ms": round(rb_sibling_ms, 2),
                "sibling_nodes_k8s_calls": rb_sibling_snap["k8s_api_calls"],
                "warm_pods_click_latency": _stats(rb_warm_ms),
                "warm_pods_k8s_calls_per_click": round(rb_warm_snap["k8s_api_calls"] / 10.0, 2),
            },
            "pod_logs_10s_window": {
                "active_mode": "sse_stream" if has_logs_stream else "polling_fallback",
                "polling": {
                    "http_requests_per_10s": 3,
                    "upstream_k8s_calls_per_10s": poll_window_upstream_k8s,
                    "ttft_latency": _stats(poll_ttft_ms),
                },
                "sse": (
                    {
                        "http_requests_per_10s": 1,
                        "upstream_k8s_calls_per_10s": sse_window_upstream_k8s,
                        "ttft_latency": _stats(sse_ttft_ms),
                    }
                    if has_logs_stream
                    else None
                ),
            },
            "metrics_404_negative_cache": {
                "summary_evaluations": 5,
                "upstream_metrics_404_calls": metrics_404_upstream_calls,
            },
        }


def format_markdown(report: dict[str, Any]) -> str:
    cfg = report["config"]
    caps = report["detected_capabilities"]
    fl = report["fleet_load"]
    rb = report["resource_browser_list"]
    pl = report["pod_logs_10s_window"]
    mc = report["metrics_404_negative_cache"]

    lines = [
        "# Tesserak Workspace Performance Benchmark",
        "",
        f"- **Timestamp (UTC)**: `{report['timestamp']}`",
        f"- **Capabilities Detected**: `fleet_summary={caps['fleet_summary_endpoint']}`, `logs_stream={caps['logs_stream_sse_endpoint']}`, `cache_backend={caps['cache_backend_module']}`",
        f"- **Simulation Config**: `N={cfg['n_clusters']} clusters`, `EKS_LATENCY={cfg['eks_latency_ms']}ms`, `AWS_STS_EKS_LATENCY={cfg['aws_latency_ms']}ms`, `DATABASE_URL={cfg['database_url']}`, `TESSERAK_DISABLE_BG_REFRESH=1`",
        "",
        "## 1. Fleet Load (5 Clusters)",
        "",
        f"- **Strategy**: `{fl['strategy']}`",
        f"- **HTTP Requests per Load**: `{fl['http_requests_per_load']}`",
        f"- **Cold Latency**: P50 `{fl['cold_latency']['p50_ms']} ms` / P95 `{fl['cold_latency']['p95_ms']} ms`",
        f"- **Cold Upstream Calls**: K8s `{fl['cold_upstream']['k8s_api_calls']}`, STS `{fl['cold_upstream']['aws_sts_calls']}`, EKS List `{fl['cold_upstream']['aws_eks_list_calls']}`, EKS Describe `{fl['cold_upstream']['aws_eks_describe_calls']}`, boto3 Clients Created `{fl['cold_upstream']['boto3_client_creations']}`",
        f"- **Warm Latency**: P50 `{fl['warm_latency']['p50_ms']} ms` / P95 `{fl['warm_latency']['p95_ms']} ms`",
        f"- **Warm Upstream Calls / Load**: K8s `{fl['warm_upstream_per_load']['k8s_api_calls']}`, STS `{fl['warm_upstream_per_load']['aws_sts_calls']}`, EKS Describe `{fl['warm_upstream_per_load']['aws_eks_describe_calls']}`",
        "",
        "## 2. Resource Browser List Clicks (`core/v1/pods` & `core/v1/nodes`)",
        "",
        f"- **HTTP Requests per Click**: `{rb['http_requests_per_click']}`",
        f"- **Cold Pods Click Latency**: P50 `{rb['cold_pods_click_latency']['p50_ms']} ms` / P95 `{rb['cold_pods_click_latency']['p95_ms']} ms`",
        f"- **Cold Pods Upstream Calls / Click**: K8s `{rb['cold_pods_k8s_calls_per_click']}` (discovery + list), AWS `{rb['cold_pods_aws_calls_per_click']}`",
        f"- **Sibling Resource Click (`core/v1/nodes` after `pods`)**: `{rb['sibling_nodes_click_ms']} ms`, K8s calls `{rb['sibling_nodes_k8s_calls']}`",
        f"- **Warm Pods Click Latency**: P50 `{rb['warm_pods_click_latency']['p50_ms']} ms` / P95 `{rb['warm_pods_click_latency']['p95_ms']} ms`",
        f"- **Warm Pods K8s Calls / Click**: `{rb['warm_pods_k8s_calls_per_click']}`",
        "",
        "## 3. Pod Logs (10s Simulated Window)",
        "",
        f"- **Active Mode**: `{pl['active_mode']}`",
        f"- **Polling (`GET /logs` @ 5s interval)**: `{pl['polling']['http_requests_per_10s']}` HTTP requests / 10s, `{pl['polling']['upstream_k8s_calls_per_10s']}` upstream K8s calls, TTFT P50 `{pl['polling']['ttft_latency']['p50_ms']} ms` / P95 `{pl['polling']['ttft_latency']['p95_ms']} ms`",
    ]
    if pl["sse"] is not None:
        sse = pl["sse"]
        lines.append(
            f"- **SSE (`GET /logs/stream`)**: `{sse['http_requests_per_10s']}` HTTP request / 10s, `{sse['upstream_k8s_calls_per_10s']}` upstream K8s call, TTFT P50 `{sse['ttft_latency']['p50_ms']} ms` / P95 `{sse['ttft_latency']['p95_ms']} ms`"
        )
    else:
        lines.append("- **SSE (`GET /logs/stream`)**: Not available (HTTP 404 — legacy polling only)")

    lines.extend([
        "",
        "## 4. Metrics 404 Negative Cache (5 Summary Evaluations)",
        "",
        f"- **Summary Evaluations (summary cache cleared between runs)**: `{mc['summary_evaluations']}`",
        f"- **Upstream `/apis/metrics.k8s.io/v1beta1/nodes` 404 Calls**: `{mc['upstream_metrics_404_calls']}`",
        "",
    ])
    return "\n".join(lines)


def main() -> int:
    parser = argparse.ArgumentParser(description="Tesserak Kubernetes Workspace ASGI Benchmark")
    parser.add_argument("--mode", choices=["auto", "before", "after"], default="auto")
    parser.add_argument("--clusters", type=int, default=5)
    parser.add_argument("--eks-latency-ms", type=float, default=120.0)
    parser.add_argument("--aws-latency-ms", type=float, default=80.0)
    parser.add_argument("--json", type=str, default=None, help="Optional path to write raw JSON metrics")
    parser.add_argument("--markdown", type=str, default=None, help="Optional path to write Markdown report")
    args = parser.parse_args()

    report = asyncio.run(
        run_benchmark(
            mode=args.mode,
            n_clusters=args.clusters,
            eks_latency_ms=args.eks_latency_ms,
            aws_latency_ms=args.aws_latency_ms,
        )
    )
    md = format_markdown(report)
    print(md)
    if args.markdown:
        md_path = Path(args.markdown)
        if not md_path.parent.exists():
            md_path.parent.mkdir(parents=True, exist_ok=True)
        md_path.write_text(md + "\n", encoding="utf-8")
    if args.json:
        json_path = Path(args.json)
        if not json_path.parent.exists():
            json_path.parent.mkdir(parents=True, exist_ok=True)
        json_path.write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
