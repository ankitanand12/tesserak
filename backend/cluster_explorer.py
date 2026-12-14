"""Bounded Kubernetes reads using only the verified operator's cluster access."""

import asyncio
import copy
import hashlib
import inspect
import json as jsonlib
import logging
import os
import re
import secrets
import time
from collections import OrderedDict
from datetime import datetime, timezone
from decimal import Decimal
from typing import Any, Optional

import yaml
from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response, WebSocket, WebSocketDisconnect
from fastapi.responses import StreamingResponse
from pydantic import BaseModel

from cache_backend import get_cache
import cluster_access as ca
from cluster_access import (
    ClusterAccess,
    build_connector_cluster_access,
    get_cluster_access,
)
from db import MetadataCacheRecord, get_db
from k8s_ws import relay_k8s_exec
from rbac_policy import (
    can_k8s_permission,
    filter_allowed_namespaces,
    filter_allowed_resources,
    is_namespace_restricted,
    require_k8s_permission,
    require_platform_permission,
    resolve_effective_permissions,
)

logger = logging.getLogger(__name__)


async def _no_store(response: Response):
    response.headers["Cache-Control"] = "private, no-store"
    response.headers["X-Content-Type-Options"] = "nosniff"


router = APIRouter(tags=["Cluster explorer"], dependencies=[Depends(_no_store)])
cluster_router = APIRouter(prefix="/api/kubernetes/{account_id}/{region}/{cluster_name}")

_LABEL = re.compile(r"[a-z0-9](?:[-a-z0-9]{0,61}[a-z0-9])?")
_VERSION = re.compile(r"v[0-9]{1,4}(?:(?:alpha|beta)[0-9]{1,4})?")
_UID = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}")
_SYMBOL = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:/-]{0,252}")
_DATE = re.compile(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d(?:\.\d{1,9})?(?:Z|[+-]\d\d:\d\d)")
_QTY = re.compile(r"\+?(\d+(?:\.\d*)?|\.\d+)([eE][+-]?\d{1,2}|[numkMGTPE]|[KMGTPE]i)?")
_SCALE = {u: Decimal(10) ** n for u, n in (
    ("", 0), ("n", -9), ("u", -6), ("m", -3), ("k", 3), ("M", 6),
    ("G", 9), ("T", 12), ("P", 15), ("E", 18),
)}
_SCALE.update({u + "i": Decimal(1024) ** n for n, u in enumerate("KMGTPE", 1)})
_GIB = Decimal(1024) ** 3
_RESOURCES = ("cpu", "memory")
_LOG_BYTES = 64 * 1024
_SUMMARY_PAGE = 50
_SUMMARY_PAGES = 20
_SUMMARY_TTL = 15
_SUMMARY_KEYS = 128
_CONNECTOR_KINDS_MEM_TTL = 180.0
_CONNECTOR_KINDS_DB_TTL = 900.0
_CONNECTOR_SUMMARY_MEM_TTL = 60.0
_CONNECTOR_SUMMARY_DB_TTL = 600.0
_CONNECTOR_NODE_MEM_TTL = 45.0
_CONNECTOR_GVR_TTL = 300.0
_CONNECTOR_LIST_TTL = 10.0
_CONNECTOR_METRICS_NEG_TTL = 120.0
_CONNECTOR_BG_TASKS: dict[str, asyncio.Task] = {}
_LOG_STREAM_MAX_SECONDS = 1800.0
_LOG_STREAM_MAX_BYTES = 16 * 1024 * 1024
_LOG_STREAM_KEEPALIVE_SECONDS = 15.0
IMAGE_REF_RE = re.compile(
    r"^[a-z0-9]+(?:[._-][a-z0-9]+)*(?::[0-9]+)?(?:/[a-z0-9]+(?:[._-][a-z0-9]+)*)*(?::[A-Za-z0-9_][A-Za-z0-9._-]{0,127}|@sha256:[a-f0-9]{64})?\Z"
)


def _clear_cache_prefix_sync(cache: Any, prefix: str) -> None:
    entries = getattr(cache, "_entries", None)
    if isinstance(entries, dict):
        for k in [k for k in list(entries.keys()) if isinstance(k, str) and k.startswith(prefix)]:
            entries.pop(k, None)
    fallback = getattr(cache, "_fallback", None)
    fb_entries = getattr(fallback, "_entries", None) if fallback is not None else None
    if isinstance(fb_entries, dict):
        for k in [k for k in list(fb_entries.keys()) if isinstance(k, str) and k.startswith(prefix)]:
            fb_entries.pop(k, None)
    if fallback is not None and hasattr(cache, "delete_prefix"):
        try:
            loop = asyncio.get_running_loop()
            loop.create_task(cache.delete_prefix(prefix))
        except RuntimeError:
            pass


class _BackedOrderedDict(OrderedDict):
    """OrderedDict compat seam whose .clear() also clears matching cache_backend keys."""

    def __init__(self, cache_prefix: str, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._cache_prefix = cache_prefix

    def clear(self) -> None:
        super().clear()
        _clear_cache_prefix_sync(get_cache(), self._cache_prefix)


_SUMMARY_CACHE = _BackedOrderedDict("ce:summary:")
_CONNECTOR_KINDS_CACHE = _BackedOrderedDict("ce:kinds:")
_CONNECTOR_NODE_CACHE = _BackedOrderedDict("ce:node:")


def _caller_scope(access: Any) -> str:
    conn = getattr(access, "connection", None)
    if conn is not None:
        parts = [
            str(getattr(conn, "id", None) or "").strip(),
            str(getattr(conn, "authMethod", None) or "").strip(),
            str(getattr(conn, "roleArn", None) or "").strip(),
            str(getattr(conn, "accessKey", None) or "").strip(),
        ]
        if any(parts):
            iam_digest = hashlib.sha256("|".join(parts).encode("utf-8")).hexdigest()[:16]
        else:
            iam_digest = "none"
    else:
        iam_digest = "none"
    subject = getattr(access, "subject", None) or "anon"
    org_id = getattr(access, "org_id", None)
    eff = getattr(access, "effective_permissions", None)
    fp = getattr(eff, "policy_fingerprint", None) if eff is not None else None
    if org_id and fp:
        return f"{org_id}:{subject}:{iam_digest}:{fp}"
    if org_id:
        return f"{org_id}:{subject}:{iam_digest}"
    if fp:
        return f"{subject}:{iam_digest}:{fp}"
    return f"{subject}:{iam_digest}"


def _access_eff(access: Any) -> Any:
    return getattr(access, "effective_permissions", None)


def _access_cluster_name(access: Any) -> str:
    cname = getattr(access, "cluster_name", None)
    if isinstance(cname, str) and cname.strip():
        return cname.strip()
    arn = getattr(access, "cluster_arn", None)
    if isinstance(arn, str) and ":cluster/" in arn:
        return arn.rsplit("/", 1)[-1]
    return ""


def _rule_matches_cluster_local(clusters: list[str], cluster_name: str) -> bool:
    if not clusters:
        return False
    if "*" in clusters:
        return True
    short = cluster_name.rsplit("/", 1)[-1] if ":cluster/" in cluster_name else cluster_name
    for rc in clusters:
        if rc == cluster_name or rc == short:
            return True
        if ":cluster/" in rc and rc.rsplit("/", 1)[-1] == short:
            return True
    return False


def _has_cluster_k8s_view(eff: Any, cluster_name: str) -> bool:
    if eff is None:
        return True
    for rule in getattr(eff, "allow_rules", []) or []:
        if not _rule_matches_cluster_local(list(rule.get("clusters") or []), cluster_name):
            continue
        actions = rule.get("actions") or []
        resources = rule.get("k8sResources") or []
        namespaces = rule.get("namespaces") or []
        if not resources or not namespaces:
            continue
        if not ("view" in actions or "*" in actions or "admin" in actions):
            continue
        ns_candidates = (
            ["default", "staging", "app", "__tesserak_wildcard_ns_probe__"]
            if "*" in namespaces
            else list(namespaces)
        )
        res_candidates = (
            ["pods", "deployments", "services", "__tesserak_wildcard_res_probe__"]
            if "*" in resources
            else list(resources)
        )
        for tns in ns_candidates:
            for tres in res_candidates:
                if can_k8s_permission(eff, cluster_name, tns, tres, "view"):
                    return True
    return False


def _has_any_ns_view(eff: Any, cluster_name: str, namespace: Optional[str], resource: str) -> bool:
    if eff is None:
        return True
    if namespace is not None:
        return can_k8s_permission(eff, cluster_name, namespace, resource, "view")
    for rule in getattr(eff, "allow_rules", []) or []:
        if not _rule_matches_cluster_local(list(rule.get("clusters") or []), cluster_name):
            continue
        actions = rule.get("actions") or []
        if not ("view" in actions or "*" in actions or "admin" in actions):
            continue
        namespaces = rule.get("namespaces") or []
        ns_candidates = (
            ["default", "staging", "app", "__tesserak_wildcard_ns_probe__"]
            if "*" in namespaces
            else list(namespaces)
        )
        for tns in ns_candidates:
            if can_k8s_permission(eff, cluster_name, tns, resource, "view"):
                return True
    return False


def _has_any_resource_view_in_ns(eff: Any, cluster_name: str, namespace: str) -> bool:
    if eff is None:
        return True
    if can_k8s_permission(eff, cluster_name, namespace, "*", "view"):
        return True
    clean_ns = (namespace or "").strip().lower()
    for rule in getattr(eff, "allow_rules", []) or []:
        if not _rule_matches_cluster_local(list(rule.get("clusters") or []), cluster_name):
            continue
        namespaces = rule.get("namespaces") or []
        norm_namespaces = [ns.strip().lower() for ns in namespaces if isinstance(ns, str)]
        if "*" not in norm_namespaces and clean_ns not in norm_namespaces:
            continue
        actions = rule.get("actions") or []
        if not ("view" in actions or "*" in actions or "admin" in actions):
            continue
        for res in rule.get("k8sResources") or []:
            test_res = "pods" if res == "*" else res
            if can_k8s_permission(eff, cluster_name, namespace, test_res, "view"):
                return True
    return False


def _short_hash(value: str) -> str:
    return hashlib.sha256((value or "").encode("utf-8")).hexdigest()[:16]


async def _invalidate_cluster_caches(access: Any) -> None:
    cache = get_cache()
    arn = getattr(access, "cluster_arn", "") or ""
    if arn:
        await cache.delete_prefix(f"ce:list:{arn}:")
        await cache.delete_prefix(f"ce:summary:{arn}:")
        await cache.delete_prefix(f"ce:node:{arn}:")
    for k in [k for k in list(_SUMMARY_CACHE.keys()) if isinstance(k, tuple) and len(k) >= 2 and k[1] == arn]:
        _SUMMARY_CACHE.pop(k, None)
    for k in [k for k in list(_CONNECTOR_NODE_CACHE.keys()) if isinstance(k, tuple) and len(k) >= 1 and k[0] == arn]:
        _CONNECTOR_NODE_CACHE.pop(k, None)
    if arn:
        try:
            short_arn = _short_hash(arn)
            with get_db().session_scope() as session:
                session.query(MetadataCacheRecord).filter(
                    MetadataCacheRecord.cache_key.like(f"k8s_summary::{short_arn}::%")
                ).delete(synchronize_session=False)
        except Exception:
            pass


def _bounded_cache_key(raw_key: str) -> str:
    return raw_key if len(raw_key) <= 120 else hashlib.sha256(raw_key.encode("utf-8")).hexdigest()


def _lru_get(cache: OrderedDict, key: Any, ttl: float):
    entry = cache.get(key)
    if entry and (time.monotonic() - entry[0]) < ttl:
        cache.move_to_end(key)
        return copy.deepcopy(entry[1])
    return None


def _lru_set(cache: OrderedDict, key: Any, value: Any, max_keys: int = 128) -> None:
    cache[key] = (time.monotonic(), copy.deepcopy(value))
    cache.move_to_end(key)
    while len(cache) > max_keys:
        cache.popitem(last=False)


def _db_cache_get(cache_key: str, max_age_seconds: float, *, include_age: bool = False):
    safe_key = _bounded_cache_key(cache_key)
    try:
        with get_db().session_scope() as session:
            row = session.get(MetadataCacheRecord, safe_key)
            if row and isinstance(row.payload_json, dict):
                ts = float(row.payload_json.get("_ts") or 0)
                age = time.time() - ts
                if age < max_age_seconds:
                    data = row.payload_json.get("data")
                    if isinstance(data, dict):
                        copied = copy.deepcopy(data)
                        return (copied, age) if include_age else copied
    except Exception:
        pass
    return (None, 0.0) if include_age else None


def _db_cache_set(cache_key: str, data: dict) -> None:
    safe_key = _bounded_cache_key(cache_key)
    try:
        payload = {"_ts": time.time(), "data": data}
        now_iso = _now()
        with get_db().session_scope() as session:
            row = session.get(MetadataCacheRecord, safe_key)
            if row:
                row.payload_json = payload
                row.updated_at = now_iso
            else:
                session.add(MetadataCacheRecord(cache_key=safe_key, payload_json=payload, updated_at=now_iso))
    except Exception:
        pass


def _now():
    return datetime.now(timezone.utc).isoformat()


def _object(x):
    return x if isinstance(x, dict) else {}


def _array(x):
    return x if isinstance(x, list) else []


def _string(x, pattern):
    return x if isinstance(x, str) and pattern.fullmatch(x) else None


def _dns(x):
    return (isinstance(x, str) and 0 < len(x) <= 253 and
            all(_LABEL.fullmatch(part) for part in x.split(".")))


def _validated(value, valid, field):
    if not valid:
        raise HTTPException(422, f"Invalid {field}.")
    return value


def _namespace(access, requested):
    if requested is not None:
        _validated(requested, _string(requested, _LABEL), "namespace")
    if access.namespace is not None and requested not in (None, access.namespace):
        raise HTTPException(403, "Namespace outside the enrolled scope.")
    return access.namespace if access.namespace is not None else requested


def _group_path(group, version):
    _validated(group, _dns(group), "API group")
    _validated(version, _string(version, _VERSION), "API version")
    return f"/api/{version}" if group == "core" else f"/apis/{group}/{version}"


def _gvr(group, version, resource):
    base = _group_path(group, version)
    _validated(resource, _string(resource, _LABEL), "resource")
    return base


def _collection(base, resource, namespaced, namespace, access, *, detail=False):
    if not namespaced:
        if access.namespace is not None:
            raise HTTPException(403, "Cluster-wide resource outside the enrolled scope.")
        if namespace is not None:
            raise HTTPException(422, "Cluster-scoped kinds do not use a namespace.")
    if namespaced and detail and namespace is None:
        raise HTTPException(422, "An object namespace is required.")
    scope = f"/namespaces/{namespace}" if namespaced and namespace else ""
    return f"{base}{scope}/{resource}"


def _page_params(limit, token):
    params = {"limit": limit}
    if token:
        params["continue"] = token
    return params


def _items(page):
    if not isinstance(page, dict) or not isinstance(page.get("items"), list):
        raise HTTPException(502, "Invalid Kubernetes list response.")
    return page["items"]


def _token(page):
    token = _object(page.get("metadata")).get("continue")
    if token is not None and (not isinstance(token, str) or len(token) > 8192):
        raise HTTPException(502, "Invalid Kubernetes continuation.")
    return token or None


def _definitions(document, group, version):
    if not isinstance(document, dict) or not isinstance(document.get("resources"), list):
        raise HTTPException(502, "Invalid Kubernetes resource discovery response.")
    if document.get("groupVersion") != (version if group == "core" else f"{group}/{version}"):
        raise HTTPException(502, "Kubernetes discovery version mismatch.")
    records = []
    for item in document["resources"]:
        item = _object(item)
        name, kind = item.get("name"), _string(item.get("kind"), _SYMBOL)
        if not (_string(name, _LABEL) and kind and type(item.get("namespaced")) is bool):
            continue  # Subresources are never navigable.
        verbs = _array(item.get("verbs"))
        if "list" in verbs or "get" in verbs:
            records.append({"group": group, "version": version, "resource": name, "kind": kind,
                            "namespaced": item["namespaced"], "can_list": "list" in verbs,
                            "can_get": "get" in verbs})
    return records


async def _definition(access, group, version, resource, verb, *, refresh: bool = False):
    base = _gvr(group, version, resource)
    is_connector = getattr(access, "mode", "enrolled") == "connector"
    if is_connector:
        scope = _caller_scope(access)
        gvr_key = f"ce:gvr:{access.cluster_arn}:{scope}:{group}:{version}"
        cache = get_cache()

        async def _load_records():
            return _definitions(await access.api_request("GET", base), group, version)

        if refresh:
            records = await _load_records()
            await cache.set(gvr_key, records, _CONNECTOR_GVR_TTL)
        else:
            records = await cache.singleflight(gvr_key, _CONNECTOR_GVR_TTL, _load_records)
    else:
        records = _definitions(await access.api_request("GET", base), group, version)
    for record in records:
        if record["resource"] == resource and record[f"can_{verb}"]:
            return base, record
    raise HTTPException(404, "Resource or operation is not served.")


async def _allowed(access, group, version, resource, verb, namespace):
    attributes = {"group": "" if group == "core" else group, "version": version,
                  "resource": resource, "verb": verb}
    if namespace:
        attributes["namespace"] = namespace
    result = await access.api_request(
        "POST", "/apis/authorization.k8s.io/v1/selfsubjectaccessreviews",
        json={"apiVersion": "authorization.k8s.io/v1", "kind": "SelfSubjectAccessReview",
              "spec": {"resourceAttributes": attributes}},
    )
    status = _object(_object(result).get("status"))
    if type(status.get("allowed")) is not bool or status.get("evaluationError"):
        raise HTTPException(503, "Kubernetes access review unavailable.")
    return status["allowed"] and not status.get("denied", False)


async def _fanout(values, operation, *, deadline, concurrency=8):
    gate = asyncio.Semaphore(concurrency)

    async def work(value):
        async with gate:
            return await operation(value)

    tasks = [asyncio.create_task(work(v)) for v in values]
    if not tasks:
        return [], []
    try:
        await asyncio.wait(tasks, timeout=max(0, deadline - time.monotonic()))
        results, errors = [], []
        for task in tasks:
            if not task.done():
                errors.append(504)
                continue
            try:
                results.append(task.result())
            except HTTPException as exc:
                if exc.status_code == 401:
                    raise
                errors.append(exc.status_code)
        return results, errors
    finally:
        for task in tasks:
            if not task.done():
                task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)


@cluster_router.get("/kinds")
async def list_kinds(namespace: Optional[str] = None, refresh: bool = False, access=Depends(get_cluster_access)):
    namespace = _namespace(access, namespace)
    eff = _access_eff(access)
    cname = _access_cluster_name(access)
    if eff is not None:
        if namespace is not None:
            if not _has_any_resource_view_in_ns(eff, cname, namespace):
                raise HTTPException(403, f"Permission denied for namespace '{namespace}' on cluster '{cname}'.")
        else:
            if not _has_cluster_k8s_view(eff, cname):
                raise HTTPException(403, f"Permission denied for cluster '{cname}'.")
    is_connector = getattr(access, "mode", "enrolled") == "connector"
    if is_connector:
        scope = _caller_scope(access)
        kinds_cache_key = f"ce:kinds:{access.cluster_arn}:{scope}:{namespace or '*'}"
        kinds_db_key = f"k8s_kinds::{_short_hash(access.cluster_arn)}::{_short_hash(scope)}::{namespace or '*'}"
        cache = get_cache()
        if not refresh:
            cached = await cache.get(kinds_cache_key)
            if cached is not None:
                return copy.deepcopy(cached)
            db_cached = await asyncio.to_thread(_db_cache_get, kinds_db_key, _CONNECTOR_KINDS_DB_TTL)
            if db_cached is not None:
                await cache.set(kinds_cache_key, db_cached, _CONNECTOR_KINDS_MEM_TTL)
                return db_cached
    deadline = time.monotonic() + 20
    apis, errors = await _fanout(
        ["/api", "/apis"], lambda p: access.api_request("GET", p), deadline=deadline)
    versions = []
    for data in apis:
        data = _object(data)
        for version in _array(data.get("versions")):
            if _string(version, _VERSION):
                versions.append(("core", version))
        for entry in _array(data.get("groups")):
            group = _object(entry).get("name")
            preferred = _object(_object(entry).get("preferredVersion")).get("version")
            if group != "core" and _dns(group):
                if is_connector:
                    if _string(preferred, _VERSION):
                        versions.append((group, preferred))
                else:
                    served = [_object(v).get("version") for v in _array(entry.get("versions"))]
                    for version in [preferred] + served:
                        if _string(version, _VERSION):
                            versions.append((group, version))
    versions = list(dict.fromkeys(versions))
    partial = bool(errors) or len(versions) > (128 if is_connector else 64)

    async def discover(pair):
        group, version = pair
        data = await access.api_request("GET", _group_path(group, version))
        return _definitions(data, group, version)

    batches, failed = await _fanout(versions[:128 if is_connector else 64], discover, deadline=deadline, concurrency=16 if is_connector else 8)
    candidates = [r for batch in batches for r in batch if not (access.namespace and not r["namespaced"])]
    if eff is not None:
        ns_restricted = is_namespace_restricted(eff, cname)
        filtered_candidates = []
        for r in candidates:
            if not r["namespaced"] and ns_restricted:
                continue
            if namespace is not None:
                if can_k8s_permission(eff, cname, namespace, r["resource"], "view"):
                    filtered_candidates.append(r)
            elif not r["namespaced"]:
                if can_k8s_permission(eff, cname, None, r["resource"], "view"):
                    filtered_candidates.append(r)
            else:
                if _has_any_ns_view(eff, cname, None, r["resource"]):
                    filtered_candidates.append(r)
        candidates = filtered_candidates
    candidates.sort(key=lambda r: (not _known(r), r["group"] != "core", r["kind"]))
    if is_connector:
        if (not apis and errors) or (not batches and failed):
            codes = errors + failed
            code = 403 if all(c == 403 for c in codes) else (504 if 504 in codes else 503)
            raise HTTPException(code, "Kubernetes API discovery unavailable.")
        payload = {"items": candidates, "partial": partial or bool(failed), "namespace": namespace}
        await cache.set(kinds_cache_key, payload, _CONNECTOR_KINDS_MEM_TTL)
        await asyncio.to_thread(_db_cache_set, kinds_db_key, payload)
        return payload

    partial |= bool(failed) or len(candidates) > 240

    async def authorize(r):
        ns = namespace if r["namespaced"] else None
        item = dict(r)
        for verb in ("list", "get"):
            key = f"can_{verb}"
            if item[key]:
                item[key] = await _allowed(access, r["group"], r["version"], r["resource"], verb, ns)
        return item if item["can_list"] or item["can_get"] else None

    records, denied = await _fanout(candidates[:240], authorize, deadline=deadline, concurrency=12)
    if (not apis and errors) or (not batches and failed) or (not records and denied):
        codes = errors + failed + denied
        code = 403 if all(c == 403 for c in codes) else (504 if 504 in codes else 503)
        raise HTTPException(code, "Kubernetes discovery or authorization review unavailable.")
    return {"items": [r for r in records if r], "partial": partial or bool(denied), "namespace": namespace}


# Project onto known schemas instead of trying to guess which arbitrary values are credentials.
_COMMON = {
    ("core", "nodes"): "Node", ("core", "namespaces"): "Namespace",
    ("core", "pods"): "Pod", ("core", "events"): "Event", ("core", "services"): "Service",
    ("core", "persistentvolumes"): "PersistentVolume",
    ("core", "persistentvolumeclaims"): "PersistentVolumeClaim",
    ("apps", "deployments"): "Deployment", ("apps", "daemonsets"): "DaemonSet",
    ("apps", "statefulsets"): "StatefulSet", ("apps", "replicasets"): "ReplicaSet",
    ("batch", "jobs"): "Job", ("batch", "cronjobs"): "CronJob",
    ("networking.k8s.io", "ingresses"): "Ingress",
    ("storage.k8s.io", "storageclasses"): "StorageClass",
    ("events.k8s.io", "events"): "Event",
}


def _known(record):
    return (record["version"] == "v1" and
            _COMMON.get((record["group"], record["resource"])) == record["kind"])


def _project(data, fields):
    data = _object(data)
    return {key: value for key, transform in fields.items() if key in data
            for value in (transform(data[key]),) if value is not None}


def _symbol(value):
    return _string(value, _SYMBOL)


def _date(value):
    return _string(value, _DATE)


def _integer(value):
    return value if type(value) is int and 0 <= value <= 2**63 - 1 else None


def _bool(value):
    return value if type(value) is bool else None


def _quantity(value):
    text = str(value)
    match = _QTY.fullmatch(text) if len(text) <= 40 else None
    if not match:
        raise ValueError("Invalid resource quantity")
    suffix = match[2] or ""
    scale = _SCALE[suffix] if suffix in _SCALE else Decimal(10) ** int(suffix[1:])
    result = Decimal(match[1]) * scale
    if result > 2**63 - 1:
        raise ValueError("Resource quantity exceeds limit")
    return result


def _quantity_text(x):
    try:
        _quantity(x)
        return str(x)
    except ValueError:
        return None


def _quantities(value):
    return _project(value, dict.fromkeys(("cpu", "memory", "pods", "storage", "ephemeral-storage"), _quantity_text))


def _resources(value):
    return _project(value, {"requests": _quantities, "limits": _quantities})


def _many(transform):
    return lambda x: [v for i in _array(x)[:256] for v in (transform(i),) if v is not None]


def _fields(*names):
    return dict.fromkeys(names, _symbol)


def _ints(*names):
    return dict.fromkeys(names, _integer)


def _condition(x):
    return _project(x, {**_fields("type", "status", "reason"), "lastTransitionTime": _date})


def _reference(x):
    return _project(x, {**_fields("apiVersion", "kind", "name", "namespace"), "uid": lambda v: _string(v, _UID)})


def _container(x):
    # Never include env/args, probes, mounts, lifecycle hooks or literal values.
    return _project(x, {"name": _symbol, "restartPolicy": _symbol, "resources": _resources})


def _pod_spec(spec):
    return _project(spec, {**_fields("nodeName", "restartPolicy", "serviceAccountName"),
                           "overhead": _quantities, "resources": _resources,
                           **dict.fromkeys(("containers", "initContainers", "ephemeralContainers"), _many(_container))})


def _metadata(obj):
    return _project(obj.get("metadata"), {
        **_fields("name", "namespace", "resourceVersion"), "uid": lambda v: _string(v, _UID),
        "creationTimestamp": _date, "deletionTimestamp": _date, "generation": _integer,
    })


def _manifest(obj, record):
    api_version = record["version"] if record["group"] == "core" else f"{record['group']}/{record['version']}"
    meta = _metadata(obj)
    manifest = {"apiVersion": api_version, "kind": record["kind"], "metadata": meta}
    if not _known(record):
        return manifest
    kind, spec, status = record["kind"], _object(obj.get("spec")), _object(obj.get("status"))
    if kind == "Event":
        manifest.update(_project(obj, {
            **_fields("type", "reason", "action"), "involvedObject": _reference, "regarding": _reference,
            "count": _integer, "deprecatedCount": _integer,
            **dict.fromkeys(("eventTime", "lastTimestamp", "deprecatedLastTimestamp"), _date),
            "series": lambda x: _project(x, {"count": _integer, "lastObservedTime": _date}),
        }))
        return manifest
    safe_spec = {}
    if kind == "Pod":
        safe_spec = _pod_spec(spec)
    elif kind == "Node":
        safe_spec = _project(spec, {"unschedulable": _bool,
                                    "taints": _many(lambda t: _project(t, _fields("key", "effect")))})
    elif kind in ("Deployment", "DaemonSet", "StatefulSet", "ReplicaSet", "Job", "CronJob"):
        safe_spec = _project(spec, {**_ints("replicas", "completions", "parallelism", "backoffLimit"),
                                    "suspend": _bool, "concurrencyPolicy": _symbol,
                                    "schedule": lambda s: _string(s, re.compile(
                                        r"(?:[0-9A-Za-z*/?,\-#]+ ){4}[0-9A-Za-z*/?,\-#]+|@[a-z]+"))})
        template = _object(_object(spec.get("jobTemplate")).get("spec")) if kind == "CronJob" else spec
        if "template" in template:
            projected = {"spec": _pod_spec(_object(template["template"]).get("spec"))}
            if kind == "CronJob":
                safe_spec["jobTemplate"] = {"spec": {"template": projected}}
            else:
                safe_spec["template"] = projected
    elif kind == "Service":
        safe_spec = _project(spec, {"type": _symbol, "ports": _many(lambda p: _project(
            p, {**_fields("name", "protocol"), **_ints("port", "nodePort")}))})
    elif kind in ("PersistentVolume", "PersistentVolumeClaim"):
        safe_spec = _project(spec, {**_fields("storageClassName", "volumeMode", "persistentVolumeReclaimPolicy"),
                                    "capacity": _quantities, "resources": _resources, "accessModes": _many(_symbol)})
    elif kind == "Ingress":
        safe_spec = _project(spec, {"ingressClassName": _symbol, "rules": _many(
            lambda r: _project(r, {"host": lambda h: h if _dns(h) else None}))})
    elif kind == "StorageClass":
        manifest.update(_project(obj, {**_fields("provisioner", "reclaimPolicy", "volumeBindingMode"),
                                       "allowVolumeExpansion": _bool}))
    safe_status = _project(status, {
        **_fields("phase"), **_ints("replicas", "readyReplicas", "availableReplicas", "updatedReplicas",
                                    "desiredNumberScheduled", "numberReady", "active", "succeeded", "failed"),
        "capacity": _quantities, "allocatable": _quantities, "conditions": _many(_condition),
        "nodeInfo": lambda n: _project(n, _fields("architecture", "operatingSystem", "kubeletVersion")),
        "startTime": _date, "completionTime": _date, "lastScheduleTime": _date,
    })
    if safe_spec:
        manifest["spec"] = safe_spec
    if safe_status:
        manifest["status"] = safe_status
    return manifest


def _row(manifest):
    meta, kind = manifest["metadata"], manifest["kind"]
    spec, state = _object(manifest.get("spec")), _object(manifest.get("status"))
    row = {"name": meta.get("name"), "namespace": meta.get("namespace"), "uid": meta.get("uid"),
           "created_at": meta.get("creationTimestamp"), "kind": kind, "status": state.get("phase")}
    if kind == "Node" and state:
        ready = any(c.get("type") == "Ready" and c.get("status") == "True" for c in state.get("conditions", []))
        row.update(ready=ready, status="Ready" if ready else "NotReady", unschedulable=bool(spec.get("unschedulable")))
    elif kind == "Pod":
        row.update(node=spec.get("nodeName"), containers=[c["name"] for c in spec.get("containers", []) if "name" in c])
    elif kind in ("Deployment", "DaemonSet", "StatefulSet", "ReplicaSet"):
        row.update(ready=state.get("readyReplicas", state.get("numberReady")),
                   desired=spec.get("replicas", state.get("desiredNumberScheduled")))
    elif kind == "Service":
        row.update(service_type=spec.get("type"), ports=[p["port"] for p in spec.get("ports", []) if "port" in p])
    elif kind == "CronJob":
        row.update(schedule=spec.get("schedule"), suspended=spec.get("suspend"))
    elif kind == "Job":
        row.update(active=state.get("active"), succeeded=state.get("succeeded"), failed=state.get("failed"))
    elif kind == "Event":
        ref = manifest.get("involvedObject") or manifest.get("regarding") or {}
        series = _object(manifest.get("series"))
        row.update(reason=manifest.get("reason"), type=manifest.get("type"), status=manifest.get("type"),
                   count=series.get("count") or manifest.get("count") or manifest.get("deprecatedCount") or 1,
                   last_seen=series.get("lastObservedTime") or manifest.get("lastTimestamp")
                   or manifest.get("deprecatedLastTimestamp") or manifest.get("eventTime") or row["created_at"],
                   involved_object={"api_version": ref.get("apiVersion"), **{k: ref.get(k) for k in ("kind", "name", "namespace", "uid")}})
    return row


def _project_object(item, record, namespace, name=None):
    if not isinstance(item, dict):
        raise HTTPException(502, "Invalid Kubernetes object.")
    manifest = _manifest(item, record)
    meta = manifest["metadata"]
    if (not meta.get("name") or (name and meta["name"] != name)
            or (record["namespaced"] and not meta.get("namespace"))
            or (namespace and meta.get("namespace") != namespace)):
        raise HTTPException(502, "Kubernetes object scope mismatch.")
    if _known(record) and item.get("kind", record["kind"]) != record["kind"]:
        raise HTTPException(502, "Kubernetes object kind mismatch.")
    return manifest


def _page(page, record, namespace, limit):
    items = _items(page)
    if len(items) > limit:
        raise HTTPException(502, "Kubernetes ignored the requested page size.")
    return {"items": [_row(_project_object(item, record, namespace)) for item in items],
            "continue_token": _token(page), "observed_at": _now()}


def _connector_manifest(obj: dict, record: dict) -> tuple[dict, bool]:
    """Return full Kubernetes manifest for connector mode, masking Secret values safely."""
    api_version = record["version"] if record["group"] == "core" else f"{record['group']}/{record['version']}"
    cloned = copy.deepcopy(obj)
    cloned.setdefault("apiVersion", api_version)
    cloned.setdefault("kind", record["kind"])
    is_secret = record["group"] == "core" and record["resource"] == "secrets"
    if is_secret:
        meta = cloned.get("metadata")
        if isinstance(meta, dict) and isinstance(meta.get("annotations"), dict):
            meta["annotations"].pop("kubectl.kubernetes.io/last-applied-configuration", None)
        for field in ("data", "stringData"):
            bucket = cloned.get(field)
            if isinstance(bucket, dict):
                cloned[field] = {
                    k: f"[REDACTED ({len(str(v))} chars)]"
                    for k, v in bucket.items()
                }
        return cloned, True
    return cloned, False


def _connector_row(obj: dict, record: dict) -> dict:
    """Build enriched table row metrics matching overview/resource browser columns."""
    meta = _object(obj.get("metadata"))
    spec = _object(obj.get("spec"))
    state = _object(obj.get("status"))
    kind = record.get("kind") or obj.get("kind") or ""
    row: dict[str, Any] = {
        "name": meta.get("name"),
        "namespace": meta.get("namespace"),
        "uid": meta.get("uid"),
        "created_at": meta.get("creationTimestamp"),
        "kind": kind,
        "status": state.get("phase"),
    }
    if kind == "Node":
        conds = _array(state.get("conditions"))
        ready = any(_object(c).get("type") == "Ready" and _object(c).get("status") == "True" for c in conds)
        errors = [
            _object(c).get("type")
            for c in conds
            if (_object(c).get("type") == "Ready" and _object(c).get("status") != "True")
            or (_object(c).get("type") in {"MemoryPressure", "DiskPressure", "PIDPressure", "NetworkUnavailable"}
                and _object(c).get("status") == "True")
        ]
        labels = _object(meta.get("labels"))
        roles = [k.split("node-role.kubernetes.io/", 1)[1] or "worker" for k in labels if k.startswith("node-role.kubernetes.io/")]
        addrs = { _object(a).get("type"): _object(a).get("address") for a in _array(state.get("addresses")) }
        ni = _object(state.get("nodeInfo"))
        cap = _object(state.get("capacity"))
        row.update(
            ready=ready,
            status="Ready" if ready else "NotReady",
            unschedulable=bool(spec.get("unschedulable")),
            roles=", ".join(sorted(roles)) or "worker",
            errors=len(errors),
            kubelet_version=ni.get("kubeletVersion"),
            internal_ip=addrs.get("InternalIP"),
            cpu_capacity=cap.get("cpu"),
            memory_capacity=cap.get("memory"),
        )
    elif kind == "Pod":
        cstatuses = _array(state.get("containerStatuses"))
        ready_cnt = sum(1 for cs in cstatuses if _object(cs).get("ready") is True)
        total_cnt = max(len(cstatuses), len(_array(spec.get("containers"))))
        restarts = sum(int(_object(cs).get("restartCount") or 0) for cs in cstatuses)
        derived = state.get("phase") or "Pending"
        if meta.get("deletionTimestamp"):
            derived = "Terminating"
        else:
            for cs in _array(state.get("initContainerStatuses")) + cstatuses:
                st = _object(_object(cs).get("state"))
                if _object(st.get("waiting")).get("reason"):
                    derived = _object(st["waiting"])["reason"]
                    break
                term = _object(st.get("terminated"))
                if term.get("reason") and term.get("exitCode", 0) != 0:
                    derived = term["reason"]
                    break
        row.update(
            status=derived,
            node=spec.get("nodeName"),
            pod_ip=state.get("podIP"),
            ready=f"{ready_cnt}/{total_cnt}",
            restarts=restarts,
            containers=[c["name"] for c in _array(spec.get("containers")) if isinstance(c, dict) and "name" in c],
        )
    elif kind in ("Deployment", "DaemonSet", "StatefulSet", "ReplicaSet"):
        desired = spec.get("replicas", state.get("desiredNumberScheduled"))
        ready_rep = state.get("readyReplicas", state.get("numberReady"))
        avail = state.get("availableReplicas", state.get("numberAvailable"))
        row.update(
            ready=f"{ready_rep or 0}/{desired or 0}" if desired is not None else ready_rep,
            desired=desired,
            available=avail,
            status="Healthy" if (desired is not None and (ready_rep or 0) >= desired) else ("Progressing" if desired else "Active"),
        )
    elif kind == "Service":
        ports = [
            f"{p.get('port')}{'/' + p.get('protocol') if p.get('protocol') else ''}"
            for p in _array(spec.get("ports")) if isinstance(p, dict) and "port" in p
        ]
        row.update(
            service_type=spec.get("type"),
            cluster_ip=spec.get("clusterIP"),
            ports=", ".join(ports) or None,
            status=spec.get("type") or "ClusterIP",
        )
    elif kind == "Ingress":
        rules = _array(spec.get("rules"))
        hosts = [r.get("host") for r in rules if isinstance(r, dict) and r.get("host")]
        lb = [_object(i).get("hostname") or _object(i).get("ip") for i in _array(_object(state.get("loadBalancer")).get("ingress"))]
        row.update(
            ingress_class=spec.get("ingressClassName"),
            hosts=", ".join(hosts) or "*",
            address=", ".join(a for a in lb if a) or None,
            status="Active" if any(lb) else "Pending",
        )
    elif kind == "CronJob":
        row.update(
            schedule=spec.get("schedule"),
            suspended=spec.get("suspend"),
            active=len(_array(state.get("active"))),
            last_seen=state.get("lastScheduleTime"),
            status="Suspended" if spec.get("suspend") else "Scheduled",
        )
    elif kind == "Job":
        row.update(
            active=state.get("active"),
            succeeded=state.get("succeeded"),
            failed=state.get("failed"),
            status="Complete" if (state.get("succeeded") or 0) > 0 and not state.get("active") else ("Failed" if state.get("failed") else "Running"),
        )
    elif kind == "Namespace":
        row.update(status=state.get("phase") or "Active")
    elif kind == "Event":
        ref = obj.get("involvedObject") or obj.get("regarding") or {}
        series = _object(obj.get("series"))
        src = _object(obj.get("source"))
        row.update(
            reason=obj.get("reason"),
            type=obj.get("type") or "Normal",
            status=obj.get("type") or "Normal",
            message=obj.get("message") or obj.get("note") or "",
            source=src.get("component") or obj.get("reportingController"),
            count=series.get("count") or obj.get("count") or obj.get("deprecatedCount") or 1,
            last_seen=series.get("lastObservedTime") or obj.get("lastTimestamp")
            or obj.get("deprecatedLastTimestamp") or obj.get("eventTime") or row["created_at"],
            involved_object={
                "api_version": ref.get("apiVersion"),
                **{k: ref.get(k) for k in ("kind", "name", "namespace", "uid")},
            },
        )
    elif kind in ("PersistentVolume", "PersistentVolumeClaim"):
        row.update(
            storage_class=spec.get("storageClassName"),
            volume_name=spec.get("volumeName"),
            status=state.get("phase"),
        )
    return {k: v for k, v in row.items() if v is not None or k in ("name", "namespace", "uid", "created_at", "kind", "status")}


def _filter_rows_by_q(items: list[dict], q: Optional[str]) -> list[dict]:
    needle = (q or "").strip().lower()
    if not needle:
        return items
    fields = ("name", "namespace", "status", "node", "reason", "message")
    return [
        row for row in items
        if any(needle in str(row.get(f) or "").lower() for f in fields)
    ]


@cluster_router.get("/resources/{group}/{version}/{resource}")
async def list_resources(
    group: str,
    version: str,
    resource: str,
    namespace: Optional[str] = None,
    limit: int = Query(50, ge=1, le=500),
    continue_token: Optional[str] = Query(None, max_length=8192),
    refresh: bool = False,
    q: Optional[str] = Query(None, max_length=128),
    access=Depends(get_cluster_access),
):
    namespace = _namespace(access, namespace)
    eff = _access_eff(access)
    cname = _access_cluster_name(access)
    if eff is not None:
        if namespace is not None:
            require_k8s_permission(eff, cname, namespace, resource, "view")
        elif not _has_any_ns_view(eff, cname, None, resource) and not can_k8s_permission(eff, cname, None, resource, "view"):
            raise HTTPException(403, f"Permission denied for 'view' on '{resource}' in {cname}.")
    is_connector = getattr(access, "mode", "enrolled") == "connector"
    if not is_connector and limit > 200:
        raise HTTPException(422, "Page limit cannot exceed 200 in enrolled mode.")
    base, record = await _definition(access, group, version, resource, "list", refresh=refresh)
    ns_restricted = False
    if eff is not None and namespace is None:
        if not record["namespaced"]:
            if is_namespace_restricted(eff, cname):
                raise HTTPException(403, f"Cluster-scoped resource '{resource}' is not permitted under namespace-restricted access.")
            require_k8s_permission(eff, cname, None, resource, "view")
        else:
            ns_restricted = is_namespace_restricted(eff, cname, resource=resource, action="view")
            if ns_restricted:
                if not _has_any_ns_view(eff, cname, None, resource):
                    raise HTTPException(403, f"Permission denied for 'view' on '{resource}' in {cname}.")
            else:
                require_k8s_permission(eff, cname, "default", resource, "view")
    path = _collection(base, resource, record["namespaced"], namespace, access)
    if is_connector:
        scope = _caller_scope(access)
        token_hash = _short_hash(continue_token) if continue_token else ""
        list_key = f"ce:list:{access.cluster_arn}:{scope}:{group}:{version}:{resource}:{namespace or '*'}:{limit}:{token_hash}"
        cache = get_cache()

        async def _load_connector_page():
            page = await access.api_request(
                "GET",
                path,
                params=_page_params(limit, continue_token),
                metadata_only=False,
            )
            items = _items(page)
            return {
                "items": [_connector_row(item, record) for item in items if isinstance(item, dict)],
                "continue_token": _token(page),
                "observed_at": _now(),
            }

        if refresh:
            payload = await _load_connector_page()
            await cache.set(list_key, payload, _CONNECTOR_LIST_TTL)
        else:
            payload = await cache.singleflight(list_key, _CONNECTOR_LIST_TTL, _load_connector_page)

        rows = copy.deepcopy(payload.get("items") or [])
        if eff is not None and namespace is None and record["namespaced"] and ns_restricted:
            rows = filter_allowed_resources(eff, cname, rows, resource, "view")
        if q and q.strip():
            rows = _filter_rows_by_q(rows, q)
        return {
            "items": rows,
            "continue_token": payload.get("continue_token"),
            "observed_at": payload.get("observed_at"),
        }

    page = await access.api_request(
        "GET", path,
        params=_page_params(limit, continue_token),
        metadata_only=not _known(record),
    )
    result = _page(page, record, namespace, limit)
    if eff is not None and namespace is None and record["namespaced"] and ns_restricted:
        result["items"] = filter_allowed_resources(eff, cname, result["items"], resource, "view")
    if q and q.strip():
        result["items"] = _filter_rows_by_q(result["items"], q)
    return result


@cluster_router.get("/resources/{group}/{version}/{resource}/{name}")
async def resource_detail(group: str, version: str, resource: str, name: str, namespace: Optional[str] = None,
                          uid: Optional[str] = None, access=Depends(get_cluster_access)):
    namespace = _namespace(access, namespace)
    eff = _access_eff(access)
    cname = _access_cluster_name(access)
    if eff is not None:
        require_k8s_permission(eff, cname, namespace, resource, "view")
    _validated(name, _dns(name) or _string(name, re.compile(r"[a-z0-9][a-z0-9:.-]{0,251}[a-z0-9]")), "resource name")
    if uid:
        _validated(uid, _string(uid, _UID), "UID")
    is_connector = getattr(access, "mode", "enrolled") == "connector"
    base, record = await _definition(access, group, version, resource, "get")
    if eff is not None and not record["namespaced"]:
        if is_namespace_restricted(eff, cname):
            raise HTTPException(
                403,
                f"Cluster-scoped resource '{resource}' is not permitted under namespace-restricted access.",
            )
        require_k8s_permission(eff, cname, None, resource, "view")
    path = _collection(base, resource, record["namespaced"], namespace, access, detail=True)
    item = await access.api_request(
        "GET", f"{path}/{name}",
        metadata_only=(False if is_connector else not _known(record)),
    )
    if is_connector:
        if not isinstance(item, dict):
            raise HTTPException(502, "Invalid Kubernetes object.")
        manifest, redacted = _connector_manifest(item, record)
        actual_uid = _object(manifest.get("metadata")).get("uid")
        if uid is not None and uid != actual_uid:
            raise HTTPException(409, "Object UID changed; the original object no longer exists.")
        spec = _object(manifest.get("spec"))
        containers = [
            c["name"] for key in ("containers", "initContainers", "ephemeralContainers")
            for c in _array(spec.get(key)) if isinstance(c, dict) and "name" in c
        ] if record["kind"] == "Pod" else []
        return {
            "summary": _connector_row(manifest, record),
            "manifest": manifest,
            "metadata_only": redacted,
            "containers": containers,
        }
    manifest = _project_object(item, record, namespace, name)
    if uid is not None and uid != manifest["metadata"].get("uid"):
        raise HTTPException(409, "Object UID changed; the original object no longer exists.")
    spec = _object(manifest.get("spec"))
    containers = [c["name"] for key in ("containers", "initContainers", "ephemeralContainers")
                  for c in spec.get(key, []) if "name" in c] if record["kind"] == "Pod" else []
    return {"summary": _row(manifest), "manifest": manifest, "metadata_only": not _known(record), "containers": containers}


@cluster_router.get("/events")
async def object_events(uid: Optional[str] = None, namespace: Optional[str] = None, limit: int = Query(50, ge=1, le=200),
                        continue_token: Optional[str] = Query(None, max_length=8192), access=Depends(get_cluster_access)):
    namespace = _namespace(access, namespace)
    eff = _access_eff(access)
    cname = _access_cluster_name(access)
    ev_ns_restricted = False
    if eff is not None:
        if namespace is not None:
            require_k8s_permission(eff, cname, namespace, "events", "view")
        elif is_namespace_restricted(eff, cname, resource="events", action="view"):
            ev_ns_restricted = True
            if not _has_any_ns_view(eff, cname, None, "events"):
                raise HTTPException(403, f"Permission denied for 'view' on 'events' in {cname}.")
        else:
            require_k8s_permission(eff, cname, "default", "events", "view")
    is_connector = getattr(access, "mode", "enrolled") == "connector"
    if not is_connector and not uid:
        raise HTTPException(422, "Object UID is required.")
    if uid:
        _validated(uid, _string(uid, _UID), "object UID")
    path = _collection("/api/v1", "events", True, namespace, access)
    params = _page_params(limit, continue_token)
    if uid:
        params["fieldSelector"] = f"involvedObject.uid={uid}"
    record = {"group": "core", "version": "v1", "resource": "events", "kind": "Event", "namespaced": True}
    raw_page = await access.api_request("GET", path, params=params)
    if is_connector:
        items = _items(raw_page)
        rows = [_connector_row(item, record) for item in items if isinstance(item, dict)]
        if eff is not None and namespace is None and ev_ns_restricted:
            rows = filter_allowed_resources(eff, cname, rows, "events", "view")
        if uid and any(r.get("involved_object", {}).get("uid") != uid for r in rows):
            raise HTTPException(502, "Kubernetes event scope mismatch.")
        return {"items": rows, "continue_token": _token(raw_page), "observed_at": _now()}
    result = _page(raw_page, record, namespace, limit)
    if eff is not None and namespace is None and ev_ns_restricted:
        result["items"] = filter_allowed_resources(eff, cname, result["items"], "events", "view")
    if any(row["involved_object"]["uid"] != uid for row in result["items"]):
        raise HTTPException(502, "Kubernetes event scope mismatch.")
    return result


@cluster_router.get("/logs")
async def pod_logs(namespace: str, pod: str, container: str, previous: bool = False,
                   tail: int = Query(100, ge=1, le=1000), access=Depends(get_cluster_access)):
    namespace = _namespace(access, namespace)
    eff = _access_eff(access)
    if eff is not None:
        require_k8s_permission(eff, _access_cluster_name(access), namespace, "pods/log", "logs")
    _validated(pod, _dns(pod), "pod name")
    _validated(container, _string(container, _LABEL), "container name")
    text = await access.api_request("GET", f"/api/v1/namespaces/{namespace}/pods/{pod}/log", params={
        "container": container, "previous": str(previous).lower(), "follow": "false",
        "tailLines": tail, "limitBytes": _LOG_BYTES,
    })
    if not isinstance(text, str) or len(text.encode("utf-8")) > _LOG_BYTES:
        raise HTTPException(502, "Invalid or oversized Kubernetes log response.")
    return {"text": text, "container": container, "previous": previous, "tail": tail, "limit_bytes": _LOG_BYTES}


def _sse_frame(event: str, data: dict[str, Any]) -> str:
    return f"event: {event}\ndata: {jsonlib.dumps(data, separators=(',', ':'))}\n\n"


@cluster_router.get("/logs/stream")
async def pod_logs_stream(
    request: Request,
    namespace: str,
    pod: str,
    container: str,
    previous: bool = False,
    tail: int = Query(200, ge=1, le=2000),
    timestamps: bool = True,
    access=Depends(get_cluster_access),
):
    namespace = _namespace(access, namespace)
    eff = _access_eff(access)
    if eff is not None:
        require_k8s_permission(eff, _access_cluster_name(access), namespace, "pods/log", "logs")
    _validated(pod, _dns(pod), "pod name")
    _validated(container, _string(container, _LABEL), "container name")
    is_connector = getattr(access, "mode", "enrolled") == "connector"
    log_path = f"/api/v1/namespaces/{namespace}/pods/{pod}/log"
    sse_headers = {
        "Content-Type": "text/event-stream",
        "Cache-Control": "private, no-store",
        "X-Accel-Buffering": "no",
    }

    if not is_connector:
        text = await access.api_request(
            "GET",
            log_path,
            params={
                "container": container,
                "previous": str(previous).lower(),
                "follow": "false",
                "tailLines": min(tail, 2000),
                "limitBytes": _LOG_BYTES,
                "timestamps": str(timestamps).lower(),
            },
        )
        if not isinstance(text, str) or len(text.encode("utf-8")) > _LOG_BYTES:
            raise HTTPException(502, "Invalid or oversized Kubernetes log response.")

        async def _enrolled_stream():
            total_bytes = 0
            for raw_line in text.splitlines():
                if await request.is_disconnected():
                    return
                frame = _sse_frame("log", {"line": raw_line})
                frame_bytes = len(frame.encode("utf-8"))
                if total_bytes + frame_bytes > _LOG_STREAM_MAX_BYTES:
                    yield _sse_frame("end", {"reason": "limit"})
                    return
                total_bytes += frame_bytes
                yield frame
            yield _sse_frame("end", {"reason": "eof"})

        return StreamingResponse(_enrolled_stream(), media_type="text/event-stream", headers=sse_headers)

    log_params = {
        "container": container,
        "previous": str(previous).lower(),
        "follow": "true",
        "tailLines": tail,
        "timestamps": str(timestamps).lower(),
    }
    ctx = access.stream_log(log_path, params=log_params)
    lines_iter = await ctx.__aenter__()

    async def _connector_stream():
        started = time.monotonic()
        total_bytes = 0
        next_task: Optional[asyncio.Task] = None
        try:
            while True:
                if await request.is_disconnected():
                    break
                elapsed = time.monotonic() - started
                if elapsed >= _LOG_STREAM_MAX_SECONDS:
                    yield _sse_frame("end", {"reason": "timeout"})
                    break
                if next_task is None:
                    next_task = asyncio.create_task(lines_iter.__anext__())
                wait_s = min(_LOG_STREAM_KEEPALIVE_SECONDS, _LOG_STREAM_MAX_SECONDS - elapsed)
                done, _ = await asyncio.wait({next_task}, timeout=max(0.01, wait_s))
                if not done:
                    if await request.is_disconnected():
                        break
                    yield ": keepalive\n\n"
                    continue
                task = next_task
                next_task = None
                try:
                    raw_line = task.result()
                except StopAsyncIteration:
                    yield _sse_frame("end", {"reason": "eof"})
                    break
                except HTTPException as exc:
                    yield _sse_frame("error", {"message": str(exc.detail)})
                    break
                except Exception as exc:
                    yield _sse_frame("error", {"message": str(exc)})
                    break
                line = str(raw_line).rstrip("\r\n")
                frame = _sse_frame("log", {"line": line})
                frame_bytes = len(frame.encode("utf-8"))
                if total_bytes + frame_bytes > _LOG_STREAM_MAX_BYTES:
                    yield _sse_frame("end", {"reason": "limit"})
                    break
                total_bytes += frame_bytes
                yield frame
        finally:
            if next_task is not None and not next_task.done():
                next_task.cancel()
                try:
                    await next_task
                except BaseException:
                    pass
            if hasattr(lines_iter, "aclose"):
                try:
                    await lines_iter.aclose()
                except Exception:
                    pass
            try:
                await ctx.__aexit__(None, None, None)
            except Exception:
                pass

    return StreamingResponse(_connector_stream(), media_type="text/event-stream", headers=sse_headers)


def _container_amount(container, category, resource):
    resources = _object(_object(container).get("resources"))
    value = _object(resources.get(category)).get(resource)
    if category == "requests" and value is None:
        # Admission defaults a missing request to the corresponding declared limit.
        value = _object(resources.get("limits")).get(resource)
    return _quantity(0 if value is None else value)


def _effective(spec, category, resource):
    steady = sum((_container_amount(c, category, resource) for c in _array(spec.get("containers"))), Decimal(0))
    running_init = peak = Decimal(0)
    for container in _array(spec.get("initContainers")):
        amount = _container_amount(container, category, resource)
        if _object(container).get("restartPolicy") == "Always":
            running_init += amount
            peak = max(peak, running_init)
        else:
            peak = max(peak, running_init + amount)
    amount = max(steady + running_init, peak)
    pod_level = _object(_object(spec.get("resources")).get(category))
    if resource in pod_level:
        amount = _quantity(pod_level[resource])
    if category == "requests" or amount != 0:
        amount += _quantity(_object(spec.get("overhead")).get(resource, 0))
    return amount


async def _fold_pages(access, path, consume):
    page_limit = 500 if getattr(access, "mode", "enrolled") == "connector" else _SUMMARY_PAGE
    token = None
    seen = set()
    for _ in range(_SUMMARY_PAGES):
        page = await access.api_request("GET", path, params=_page_params(page_limit, token))
        items = _items(page)
        if len(items) > page_limit:
            raise HTTPException(502, "Kubernetes ignored the requested summary bound.")
        for item in items:
            if not isinstance(item, dict):
                raise HTTPException(502, "Invalid Kubernetes summary object.")
            consume(item)
        token = _token(page)
        if not token:
            return
        if token in seen:
            raise HTTPException(502, "Kubernetes returned a repeated continuation.")
        seen.add(token)
    raise HTTPException(413, "Summary exceeds the collection bound.")


async def _nodes(access, raw_items_out: Optional[list[dict]] = None):
    tally = {"total": 0, "ready": 0, "not_ready": 0, "unschedulable": 0}
    names = set()
    quantities = {r: {"capacity": Decimal(0), "allocatable": Decimal(0)} for r in _RESOURCES}

    def consume(node):
        if raw_items_out is not None and len(raw_items_out) < 500:
            raw_items_out.append(node)
        status = _object(node.get("status"))
        name = _object(node.get("metadata")).get("name")
        if not _dns(name) or name in names:
            raise HTTPException(502, "Invalid or duplicate node.")
        names.add(name)
        ready = any(_object(c).get("type") == "Ready" and _object(c).get("status") == "True"
                    for c in _array(status.get("conditions")))
        tally["total"] += 1
        tally["ready" if ready else "not_ready"] += 1
        tally["unschedulable"] += int(_object(node.get("spec")).get("unschedulable") is True)
        for resource, fields in quantities.items():
            for field in fields:
                value = _object(status.get(field)).get(resource)
                if value is None:
                    fields[field] = None
                elif fields[field] is not None:
                    fields[field] += _quantity(value)

    await _fold_pages(access, "/api/v1/nodes", consume)
    return tally, names, quantities


async def _pods(access, namespace):
    tally = {"total": 0, "pending": 0, "failed": 0}
    quantities = {r: {"requests": Decimal(0), "limits": Decimal(0)} for r in _RESOURCES}

    def consume(pod):
        if namespace and _object(pod.get("metadata")).get("namespace") != namespace:
            raise HTTPException(502, "Kubernetes returned an out-of-scope pod.")
        phase = _object(pod.get("status")).get("phase")
        spec = _object(pod.get("spec"))
        tally["total"] += 1
        tally["pending"] += int(phase == "Pending")
        tally["failed"] += int(phase == "Failed")
        # Only nonterminal, bound pods consume a node's scheduling allocation.
        if phase in ("Succeeded", "Failed") or not spec.get("nodeName"):
            return
        for resource, fields in quantities.items():
            for field in fields:
                fields[field] += _effective(spec, field, resource)

    await _fold_pages(access, _collection("/api/v1", "pods", True, namespace, access), consume)
    return tally, quantities


async def _metrics(access, *, refresh: bool = False):
    is_connector = getattr(access, "mode", "enrolled") == "connector"
    neg_key: Optional[str] = None
    cache = get_cache() if is_connector else None
    if is_connector and cache is not None:
        scope = _caller_scope(access)
        neg_key = f"ce:metrics404:{access.cluster_arn}:{scope}"
        if not refresh:
            cached_neg = await cache.get(neg_key)
            if cached_neg == "not_served":
                raise HTTPException(404, "Kubernetes metrics API is not served.")

    samples = {}

    def consume(metric):
        name = _object(metric.get("metadata")).get("name")
        if not _dns(name) or name in samples:
            raise HTTPException(502, "Invalid or duplicate node metrics.")
        usage = _object(metric.get("usage"))
        samples[name] = {r: _quantity(usage[r]) if r in usage else None for r in _RESOURCES}

    try:
        await _fold_pages(access, "/apis/metrics.k8s.io/v1beta1/nodes", consume)
    except HTTPException as exc:
        if is_connector and cache is not None and neg_key and exc.status_code == 404:
            await cache.set(neg_key, "not_served", _CONNECTOR_METRICS_NEG_TTL)
        raise
    if is_connector and cache is not None and neg_key:
        await cache.delete(neg_key)
    return samples


async def _version(access):
    data = await access.api_request("GET", "/version")
    version = _string(_object(data).get("gitVersion"), re.compile(r"v[0-9][0-9A-Za-z.+-]{1,100}"))
    if not version:
        raise HTTPException(502, "Invalid Kubernetes server version.")
    return version


async def _part(work):
    try:
        return await asyncio.wait_for(work, timeout=12), None
    except HTTPException as exc:
        if exc.status_code == 401:
            raise
        return None, {403: "forbidden", 404: "not_served", 410: "expired_page", 413: "collection_limit",
                      429: "throttled", 504: "timeout"}.get(exc.status_code, "unavailable")
    except (TimeoutError, asyncio.TimeoutError):
        return None, "timeout"
    except ValueError:
        return None, "invalid_quantity"


def _format_amount(value, resource):
    return None if value is None else float(value / _GIB if resource == "memory" else value)


async def _cache_permitted(access, cached):
    checks = []
    for part, group, version, resource in (("nodes", "core", "v1", "nodes"), ("pods", "core", "v1", "pods"),
                                           ("metrics", "metrics.k8s.io", "v1beta1", "nodes")):
        if cached["availability"][part] in ("available", "incomplete"):
            checks.append(_part(_allowed(access, group, version, resource, "list",
                                         access.namespace if part == "pods" else None)))
    return bool(checks) and all(allowed is True and not error for allowed, error in await asyncio.gather(*checks))


async def _resolve_summary_allowed_namespaces(access, eff: Any, cname: str) -> list[str]:
    candidate_ns: set[str] = set()
    needs_cluster_ns_list = False
    for rule in getattr(eff, "allow_rules", []) or []:
        if not _rule_matches_cluster_local(list(rule.get("clusters") or []), cname):
            continue
        actions = rule.get("actions") or []
        if not ("view" in actions or "*" in actions or "admin" in actions):
            continue
        for ns in rule.get("namespaces") or []:
            if ns == "*":
                needs_cluster_ns_list = True
            elif isinstance(ns, str) and ns.strip():
                candidate_ns.add(ns.strip().lower())
    if needs_cluster_ns_list:
        try:
            ns_page = await access.api_request("GET", "/api/v1/namespaces", params={"limit": 200})
            for item in _array(_object(ns_page).get("items")):
                ns_name = _object(_object(item).get("metadata")).get("name")
                if isinstance(ns_name, str) and ns_name:
                    candidate_ns.add(ns_name)
        except HTTPException:
            pass
        except Exception:
            pass
    return filter_allowed_namespaces(eff, cname, sorted(candidate_ns), resource="pods", action="view")


async def _pods_multi_ns(access, namespaces: list[str]):
    total_tally = {"total": 0, "pending": 0, "failed": 0}
    total_quantities = {r: {"requests": Decimal(0), "limits": Decimal(0)} for r in _RESOURCES}
    results = await asyncio.gather(*(_pods(access, ns) for ns in namespaces))
    for tally, quantities in results:
        total_tally["total"] += tally["total"]
        total_tally["pending"] += tally["pending"]
        total_tally["failed"] += tally["failed"]
        for resource in _RESOURCES:
            for field in ("requests", "limits"):
                total_quantities[resource][field] += quantities[resource][field]
    return total_tally, total_quantities


async def _compute_cluster_summary(
    access,
    namespace: Optional[str],
    *,
    refresh: bool = False,
    allowed_namespaces: Optional[list[str]] = None,
    allow_nodes: bool = True,
) -> tuple[dict[str, Any], bool]:
    is_connector = getattr(access, "mode", "enrolled") == "connector"
    connector_node_items: Optional[list[dict]] = [] if is_connector else None
    if allowed_namespaces is not None:
        pods_coro = _pods(access, allowed_namespaces[0]) if len(allowed_namespaces) == 1 else _pods_multi_ns(access, allowed_namespaces)
        operations = {"pods": pods_coro, "version": _version(access)}
    else:
        operations = {"pods": _pods(access, namespace), "version": _version(access)}
        if not namespace and allow_nodes:
            operations.update(nodes=_nodes(access, connector_node_items), metrics=_metrics(access, refresh=refresh))
    collected = dict(zip(operations, await asyncio.gather(*(_part(w) for w in operations.values()))))
    default_scope_reason = "restricted" if (allowed_namespaces is not None or not allow_nodes) else "namespace_scope"
    nodes, node_error = collected.get("nodes", (None, default_scope_reason))
    pods, pod_error = collected["pods"]
    samples, metrics_error = collected.get("metrics", (None, default_scope_reason))
    version, version_error = collected["version"]
    availability = {"nodes": node_error or "available", "pods": pod_error or "available",
                    "metrics": metrics_error or "available", "version": version_error or "available"}
    node_counts = nodes[0] if nodes else None
    pod_counts = pods[0] if pods else None
    amounts = {}
    coverage = {"expected": len(nodes[1]) if nodes else None, "reporting": None}
    if samples is not None:
        coverage["reporting"] = len(nodes[1].intersection(samples)) if nodes else len(samples)
    for resource in _RESOURCES:
        values = {k: None for k in ("capacity", "allocatable", "requests", "limits", "usage")}
        if nodes:
            values.update(nodes[2][resource])
            if None in nodes[2][resource].values():
                availability["nodes"] = "incomplete"
        if pods:
            values.update(pods[1][resource])
        if samples is not None:
            if nodes and nodes[1] and all(n in samples and samples[n][resource] is not None for n in nodes[1]):
                values["usage"] = sum(samples[n][resource] for n in nodes[1])
            else:
                availability["metrics"] = "incomplete"
        amounts[resource] = {k: _format_amount(v, resource) for k, v in values.items()}
    health = "unknown"
    if ((node_counts and (node_counts["not_ready"] or node_counts["unschedulable"])) or
            (pod_counts and (pod_counts["pending"] or pod_counts["failed"]))):
        health = "warning"
    elif (node_counts and node_counts["total"] and pod_counts is not None) or (allowed_namespaces is not None and pod_counts is not None):
        health = "healthy"
    missing = [k for k, v in availability.items() if v != "available"]
    result = {"observed_at": _now(), "partial": bool(missing), "unavailable": missing,
              "availability": availability, "health": health, "namespace": namespace, "version": version,
              "nodes": node_counts, "pods": pod_counts, "metrics_coverage": coverage, **amounts}
    if is_connector:
        node_items = connector_node_items or []
        if not node_items and not namespace and allowed_namespaces is None and allow_nodes:
            try:
                node_items = (await access.api_request("GET", "/api/v1/nodes", params={"limit": 200})).get("items", [])
            except Exception:
                node_items = []
        error_nodes = []
        instance_counts: dict[str, int] = {}
        node_rows = []
        for n in node_items:
            nmeta = _object(n.get("metadata"))
            nspec = _object(n.get("spec"))
            nstatus = _object(n.get("status"))
            labels = _object(nmeta.get("labels"))
            itype = labels.get("node.kubernetes.io/instance-type") or labels.get("beta.kubernetes.io/instance-type") or "unknown"
            instance_counts[itype] = instance_counts.get(itype, 0) + 1
            conds = _array(nstatus.get("conditions"))
            err_types = [
                _object(c).get("type") for c in conds
                if (_object(c).get("type") == "Ready" and _object(c).get("status") != "True")
                or (_object(c).get("type") in {"MemoryPressure", "DiskPressure", "PIDPressure", "NetworkUnavailable"}
                    and _object(c).get("status") == "True")
            ]
            if err_types:
                error_nodes.append({"name": nmeta.get("name"), "conditions": err_types})
            cap = _object(nstatus.get("capacity"))
            alloc = _object(nstatus.get("allocatable"))
            node_rows.append({
                "name": nmeta.get("name"),
                "instanceType": itype,
                "unschedulable": bool(nspec.get("unschedulable")),
                "errors": err_types,
                "cpuCapacity": float(_quantity(cap.get("cpu", 0))),
                "memoryCapacityGiB": float(_quantity(cap.get("memory", 0)) / _GIB),
                "cpuAllocatable": float(_quantity(alloc.get("cpu", 0))),
                "memoryAllocatableGiB": float(_quantity(alloc.get("memory", 0)) / _GIB),
            })
        result["node_errors"] = error_nodes
        result["instance_types"] = [{"type": k, "count": v} for k, v in sorted(instance_counts.items(), key=lambda kv: -kv[1])]
        result["node_items"] = node_rows
        if error_nodes and result["health"] == "healthy":
            result["health"] = "warning"
    return result, bool(nodes or pods)


@cluster_router.get("/summary")
async def cluster_summary(refresh: bool = False, access=Depends(get_cluster_access)):
    namespace = _namespace(access, None)
    eff = _access_eff(access)
    cname = _access_cluster_name(access)
    allowed_namespaces: Optional[list[str]] = None
    allow_nodes = True
    if eff is not None:
        if is_namespace_restricted(eff, cname, resource="pods", action="view"):
            allowed_namespaces = await _resolve_summary_allowed_namespaces(access, eff, cname)
            if not allowed_namespaces:
                raise HTTPException(403, f"Permission denied: no namespaces permitted for summary on '{cname}'.")
            allow_nodes = False
        else:
            require_k8s_permission(eff, cname, "default", "pods", "view")
            allow_nodes = can_k8s_permission(eff, cname, None, "nodes", "view") and not is_namespace_restricted(eff, cname)

    is_connector = getattr(access, "mode", "enrolled") == "connector"
    if is_connector:
        user_email = getattr(access, "user_email", None)
        issuer = getattr(access, "issuer", None) or "urn:tesserak:connector"
        if user_email:
            _record_active_fleet_user(user_email, issuer, org_id=getattr(access, "org_id", None))
        scope = _caller_scope(access)
        summary_key = f"ce:summary:{access.cluster_arn}:{scope}:{namespace or '*'}"
        db_summary_key = f"k8s_summary::{_short_hash(access.cluster_arn)}::{_short_hash(scope)}::{namespace or '*'}"
        cache = get_cache()
        if not refresh:
            cached = await cache.get(summary_key)
            if cached is not None:
                return copy.deepcopy(cached)
            db_cached, age = await asyncio.to_thread(_db_cache_get, db_summary_key, _CONNECTOR_SUMMARY_DB_TTL, include_age=True)
            if db_cached is not None:
                await cache.set(summary_key, db_cached, _CONNECTOR_SUMMARY_MEM_TTL)
                if age >= _CONNECTOR_SUMMARY_MEM_TTL and db_summary_key not in _CONNECTOR_BG_TASKS:
                    async def _bg_refresh_summary(acc=access, k=db_summary_key) -> None:
                        try:
                            await cluster_summary(refresh=True, access=acc)
                        except Exception:
                            pass
                        finally:
                            _CONNECTOR_BG_TASKS.pop(k, None)
                    _CONNECTOR_BG_TASKS[db_summary_key] = asyncio.create_task(_bg_refresh_summary())
                return db_cached

        has_data = False

        async def _load_summary():
            nonlocal has_data
            if allowed_namespaces is not None or not allow_nodes:
                res, ok = await _compute_cluster_summary(
                    access,
                    namespace,
                    refresh=refresh,
                    allowed_namespaces=allowed_namespaces,
                    allow_nodes=allow_nodes,
                )
            else:
                res, ok = await _compute_cluster_summary(access, namespace, refresh=refresh)
            has_data = ok
            if ok:
                await asyncio.to_thread(_db_cache_set, db_summary_key, res)
            return res

        if refresh:
            result = await _load_summary()
            if has_data:
                await cache.set(summary_key, result, _CONNECTOR_SUMMARY_MEM_TTL)
        else:
            result = await cache.singleflight(summary_key, _CONNECTOR_SUMMARY_MEM_TTL, _load_summary)
            if not (result.get("nodes") or result.get("pods")):
                await cache.delete(summary_key)
        return copy.deepcopy(result)

    key = (access.subject, access.cluster_arn, namespace)
    entry = _SUMMARY_CACHE.get(key)
    if entry and time.monotonic() - entry[0] < _SUMMARY_TTL and await _cache_permitted(access, entry[1]):
        data = dict(entry[1])
        version, error = await _part(_version(access))
        data["version"] = version
        data["availability"] = {**data["availability"], "version": error or "available"}
        data["unavailable"] = [k for k, v in data["availability"].items() if v != "available"]
        data["partial"] = bool(data["unavailable"])
        return data

    if allowed_namespaces is not None or not allow_nodes:
        result, has_data = await _compute_cluster_summary(
            access,
            namespace,
            refresh=refresh,
            allowed_namespaces=allowed_namespaces,
            allow_nodes=allow_nodes,
        )
    else:
        result, has_data = await _compute_cluster_summary(access, namespace, refresh=refresh)
    if has_data:
        _SUMMARY_CACHE[key] = (time.monotonic(), copy.deepcopy(result))
        _SUMMARY_CACHE.move_to_end(key)
        if len(_SUMMARY_CACHE) > _SUMMARY_KEYS:
            _SUMMARY_CACHE.popitem(last=False)
    return result


# --- Connector-only extended Kubernetes resource & node operations ---

def _require_connector(access):
    if getattr(access, "mode", "enrolled") != "connector":
        raise HTTPException(403, "Operation requires direct AWS IAM connector mode.")


class GrantAccessRequest(BaseModel):
    policyLevel: str = "view"


async def _require_access_admin(request: Request) -> Any:
    """Grant/revoke mutate the shared workspace connector role, so only the workspace owner may.

    A non-owner would otherwise be able to downgrade or revoke the very access entry that
    keeps write/`exec`/Terminal working for `owner` and `operator` members. The live
    `/access-status` read shares this gate so an owner sees the same tier the UI lets them
    change, and so the status payload never leaks the connector's principal to a member.
    """
    import org_context

    tenant = await org_context.resolve_tenant_context(request, allow_default_email=False)
    eff = await asyncio.to_thread(
        resolve_effective_permissions, tenant.org_id, tenant.user_email, db=get_db()
    )
    require_platform_permission(eff, "clusters:write")
    if tenant.base_role != "owner":
        raise HTTPException(403, "Granting or revoking cluster access requires the workspace owner role.")
    return tenant


@cluster_router.get("/access-status")
async def cluster_access_status(account_id: str, region: str, cluster_name: str, request: Request):
    """Live view of the connector role's EKS access entry for the Cluster Details panel.

    Deliberately independent of a failing request: `ClusterAccessBanner` only appears once
    access is already broken, so this is how an owner inspects or re-tiers the grant while
    the cluster still answers `200 OK`.
    """
    tenant = await _require_access_admin(request)
    return await ca.get_connector_eks_access_status(
        tenant.user_email, account_id, region, cluster_name, org_id=tenant.org_id
    )


@cluster_router.get("/access-policies")
async def list_access_policies():
    """Selectable EKS access tiers for the grant flow (least privilege first)."""
    return {"levels": ca.eks_access_policy_levels(), "defaultLevel": "view"}


@cluster_router.post("/grant-access")
async def grant_cluster_access(
    account_id: str, region: str, cluster_name: str, body: GrantAccessRequest, request: Request
):
    tenant = await _require_access_admin(request)
    result = await ca.grant_connector_eks_access(
        tenant.user_email,
        account_id,
        region,
        cluster_name,
        body.policyLevel,
        org_id=tenant.org_id,
    )
    await _invalidate_explorer_caches(account_id, region, cluster_name)
    return result


@cluster_router.delete("/grant-access")
async def revoke_cluster_access(account_id: str, region: str, cluster_name: str, request: Request):
    tenant = await _require_access_admin(request)
    result = await ca.revoke_connector_eks_access(
        tenant.user_email, account_id, region, cluster_name, org_id=tenant.org_id
    )
    await _invalidate_explorer_caches(account_id, region, cluster_name)
    return result


@cluster_router.get("/access-audit")
async def cluster_access_audit(account_id: str, region: str, cluster_name: str, request: Request):
    import org_context

    tenant = await org_context.resolve_tenant_context(request, allow_default_email=False)
    entries = await ca.list_cluster_access_audit(account_id, region, cluster_name, org_id=tenant.org_id)
    return {"entries": entries}


async def _invalidate_explorer_caches(account_id: str, region: str, cluster_name: str) -> None:
    cache = get_cache()
    arn = f"arn:aws:eks:{region}:{account_id}:cluster/{cluster_name}"
    for prefix in (f"ce:list:{arn}:", f"ce:summary:{arn}:", f"ce:node:{arn}:"):
        await cache.delete_prefix(prefix)
    for k in [k for k in list(_SUMMARY_CACHE.keys()) if isinstance(k, tuple) and len(k) >= 2 and k[1] == arn]:
        _SUMMARY_CACHE.pop(k, None)
    for k in [k for k in list(_CONNECTOR_NODE_CACHE.keys()) if isinstance(k, tuple) and k and k[0] == arn]:
        _CONNECTOR_NODE_CACHE.pop(k, None)
    try:
        short_arn = _short_hash(arn)
        with get_db().session_scope() as session:
            session.query(MetadataCacheRecord).filter(
                MetadataCacheRecord.cache_key.like(f"k8s_summary::{short_arn}::%")
            ).delete(synchronize_session=False)
    except Exception:
        pass


class CordonRequest(BaseModel):
    unschedulable: bool


class ApplyYamlRequest(BaseModel):
    yaml: str
    default_namespace: str = "default"


def _fmt_cpu(m_cores: Decimal) -> str:
    return f"{float(m_cores):.2f} cores"


def _fmt_mem_gib(bytes_val: Decimal) -> str:
    gib = bytes_val / _GIB
    return f"{float(gib):.2f} GiB"


@cluster_router.get("/nodes/{node_name}/detail")
async def node_detail(node_name: str, refresh: bool = False, access=Depends(get_cluster_access)):
    _require_connector(access)
    _validated(node_name, _dns(node_name), "node name")
    eff = _access_eff(access)
    cname = _access_cluster_name(access)
    if eff is not None:
        if is_namespace_restricted(eff, cname):
            raise HTTPException(
                403,
                "Cluster-scoped resource 'nodes' is not permitted under namespace-restricted access.",
            )
        require_k8s_permission(eff, cname, None, "nodes", "view")
    scope = _caller_scope(access)
    node_cache_key = f"ce:node:{access.cluster_arn}:{scope}:{node_name}"
    cache = get_cache()
    if not refresh:
        cached_node = await cache.get(node_cache_key)
        if cached_node is not None:
            return copy.deepcopy(cached_node)

    neg_key = f"ce:metrics404:{access.cluster_arn}:{scope}"

    async def _fetch_metric():
        if not refresh and await cache.get(neg_key) == "not_served":
            return None
        try:
            return await access.api_request("GET", f"/apis/metrics.k8s.io/v1beta1/nodes/{node_name}")
        except HTTPException:
            return None

    node, pods_page, raw_metric = await asyncio.gather(
        access.api_request("GET", f"/api/v1/nodes/{node_name}"),
        access.api_request(
            "GET", "/api/v1/pods",
            params={"fieldSelector": f"spec.nodeName={node_name}", "limit": 500},
        ),
        _fetch_metric(),
    )
    metric_usage: Optional[dict[str, Decimal]] = None
    if isinstance(raw_metric, dict):
        u = _object(raw_metric.get("usage"))
        metric_usage = {
            "cpu": _quantity(u["cpu"]) if "cpu" in u else Decimal(0),
            "memory": _quantity(u["memory"]) if "memory" in u else Decimal(0),
        }

    meta = _object(node.get("metadata"))
    spec = _object(node.get("spec"))
    status = _object(node.get("status"))
    cap = _object(status.get("capacity"))
    alloc = _object(status.get("allocatable"))
    labels = _object(meta.get("labels"))
    annotations = _object(meta.get("annotations"))
    taints = _array(spec.get("taints"))
    conditions = _array(status.get("conditions"))
    ni = _object(status.get("nodeInfo"))
    addrs = {_object(a).get("type"): _object(a).get("address") for a in _array(status.get("addresses"))}
    roles = [k.split("node-role.kubernetes.io/", 1)[1] or "worker" for k in labels if k.startswith("node-role.kubernetes.io/")]

    cap_cpu = _quantity(cap.get("cpu", 0))
    alloc_cpu = _quantity(alloc.get("cpu", 0))
    cap_mem = _quantity(cap.get("memory", 0))
    alloc_mem = _quantity(alloc.get("memory", 0))
    cap_ephem = _quantity(cap.get("ephemeral-storage", 0))
    alloc_ephem = _quantity(alloc.get("ephemeral-storage", 0))
    cap_pods = _quantity(cap.get("pods", 0))
    alloc_pods = _quantity(alloc.get("pods", 0))

    req_cpu_total = lim_cpu_total = req_mem_total = lim_mem_total = Decimal(0)
    pod_items = _array(pods_page.get("items"))
    if eff is not None:
        pod_items = filter_allowed_resources(eff, cname, pod_items, "pods", "view")
    pod_rows = []
    for p in pod_items:
        pmeta = _object(p.get("metadata"))
        pspec = _object(p.get("spec"))
        pstatus = _object(p.get("status"))
        phase = pstatus.get("phase") or "Unknown"
        p_req_cpu = _effective(pspec, "requests", "cpu")
        p_lim_cpu = _effective(pspec, "limits", "cpu")
        p_req_mem = _effective(pspec, "requests", "memory")
        p_lim_mem = _effective(pspec, "limits", "memory")
        if phase not in ("Succeeded", "Failed"):
            req_cpu_total += p_req_cpu
            lim_cpu_total += p_lim_cpu
            req_mem_total += p_req_mem
            lim_mem_total += p_lim_mem
        cstatuses = _array(pstatus.get("containerStatuses"))
        restarts = sum(int(_object(cs).get("restartCount") or 0) for cs in cstatuses)
        pod_rows.append({
            "name": pmeta.get("name"),
            "namespace": pmeta.get("namespace"),
            "uid": pmeta.get("uid"),
            "status": phase,
            "restarts": restarts,
            "cpuReq": round(float(p_req_cpu * 1000), 1),
            "cpuReqPct": round(float(p_req_cpu / alloc_cpu * 100), 1) if alloc_cpu else 0,
            "cpuLim": round(float(p_lim_cpu * 1000), 1),
            "cpuLimPct": round(float(p_lim_cpu / alloc_cpu * 100), 1) if alloc_cpu else 0,
            "memReqMiB": round(float(p_req_mem / (1024 ** 2)), 1),
            "memReqPct": round(float(p_req_mem / alloc_mem * 100), 1) if alloc_mem else 0,
            "memLimMiB": round(float(p_lim_mem / (1024 ** 2)), 1),
            "memLimPct": round(float(p_lim_mem / alloc_mem * 100), 1) if alloc_mem else 0,
            "created_at": pmeta.get("creationTimestamp"),
        })

    ready = any(_object(c).get("type") == "Ready" and _object(c).get("status") == "True" for c in conditions)
    resources_table = [
        {
            "resource": "cpu",
            "requestsPct": round(float(req_cpu_total / alloc_cpu * 100), 1) if alloc_cpu else 0,
            "requestsText": f"{round(float(req_cpu_total), 2)} cores",
            "limitsPct": round(float(lim_cpu_total / alloc_cpu * 100), 1) if alloc_cpu else 0,
            "limitsText": f"{round(float(lim_cpu_total), 2)} cores",
            "usageText": f"{round(float(metric_usage['cpu']), 2)} cores" if metric_usage else "—",
            "allocatableText": _fmt_cpu(alloc_cpu),
            "capacityText": _fmt_cpu(cap_cpu),
        },
        {
            "resource": "memory",
            "requestsPct": round(float(req_mem_total / alloc_mem * 100), 1) if alloc_mem else 0,
            "requestsText": _fmt_mem_gib(req_mem_total),
            "limitsPct": round(float(lim_mem_total / alloc_mem * 100), 1) if alloc_mem else 0,
            "limitsText": _fmt_mem_gib(lim_mem_total),
            "usageText": _fmt_mem_gib(metric_usage["memory"]) if metric_usage else "—",
            "allocatableText": _fmt_mem_gib(alloc_mem),
            "capacityText": _fmt_mem_gib(cap_mem),
        },
        {
            "resource": "pods",
            "requestsPct": round(len([r for r in pod_rows if r["status"] not in ("Succeeded", "Failed")]) / float(alloc_pods) * 100, 1) if alloc_pods else 0,
            "requestsText": str(len([r for r in pod_rows if r["status"] not in ("Succeeded", "Failed")])),
            "limitsPct": None,
            "limitsText": "—",
            "usageText": str(len(pod_rows)),
            "allocatableText": str(int(alloc_pods)),
            "capacityText": str(int(cap_pods)),
        },
        {
            "resource": "ephemeral-storage",
            "requestsPct": None,
            "requestsText": "—",
            "limitsPct": None,
            "limitsText": "—",
            "usageText": "—",
            "allocatableText": _fmt_mem_gib(alloc_ephem),
            "capacityText": _fmt_mem_gib(cap_ephem),
        },
    ]
    detail_payload = {
        "overview": {
            "name": meta.get("name"),
            "uid": meta.get("uid"),
            "status": "Ready" if ready else "NotReady",
            "roles": ", ".join(sorted(roles)) or "none",
            "kubeletVersion": ni.get("kubeletVersion"),
            "unschedulable": bool(spec.get("unschedulable")),
            "createdAt": meta.get("creationTimestamp"),
            "internalIp": addrs.get("InternalIP"),
            "externalIp": addrs.get("ExternalIP") or "—",
            "osImage": ni.get("osImage"),
            "architecture": ni.get("architecture"),
            "kernelVersion": ni.get("kernelVersion"),
            "containerRuntime": ni.get("containerRuntimeVersion"),
            "instanceType": labels.get("node.kubernetes.io/instance-type") or labels.get("beta.kubernetes.io/instance-type"),
            "zone": labels.get("topology.kubernetes.io/zone") or labels.get("failure-domain.beta.kubernetes.io/zone"),
        },
        "resources": resources_table,
        "labels": labels,
        "annotations": annotations,
        "taints": taints,
        "conditions": conditions,
        "pods": pod_rows,
        "manifest": node,
    }
    await cache.set(node_cache_key, detail_payload, _CONNECTOR_NODE_MEM_TTL)
    return detail_payload


@cluster_router.patch("/nodes/{node_name}/cordon")
async def cordon_node(node_name: str, body: CordonRequest, access=Depends(get_cluster_access)):
    _require_connector(access)
    _validated(node_name, _dns(node_name), "node name")
    eff = _access_eff(access)
    cname = _access_cluster_name(access)
    if eff is not None:
        if is_namespace_restricted(eff, cname):
            raise HTTPException(
                403,
                "Cluster-scoped resource 'nodes' is not permitted under namespace-restricted access.",
            )
        require_k8s_permission(eff, cname, None, "nodes", "edit")
    updated = await access.api_request(
        "PATCH",
        f"/api/v1/nodes/{node_name}",
        json={"spec": {"unschedulable": body.unschedulable}},
        content_type="application/merge-patch+json",
    )
    await _invalidate_cluster_caches(access)
    return {"name": node_name, "unschedulable": bool(_object(updated.get("spec")).get("unschedulable"))}


@cluster_router.delete("/resources/{group}/{version}/{resource}/{name}")
async def delete_resource(
    group: str,
    version: str,
    resource: str,
    name: str,
    namespace: Optional[str] = None,
    access=Depends(get_cluster_access),
):
    _require_connector(access)
    namespace = _namespace(access, namespace)
    _validated(name, _dns(name) or _string(name, re.compile(r"[a-z0-9][a-z0-9:.-]{0,251}[a-z0-9]")), "resource name")
    eff = _access_eff(access)
    cname = _access_cluster_name(access)
    if eff is not None:
        require_k8s_permission(eff, cname, namespace, resource, "delete")
    base, record = await _definition(access, group, version, resource, "get")
    if eff is not None and not record["namespaced"]:
        if is_namespace_restricted(eff, cname):
            raise HTTPException(
                403,
                f"Cluster-scoped resource '{resource}' is not permitted under namespace-restricted access.",
            )
        require_k8s_permission(eff, cname, None, resource, "delete")
    path = _collection(base, resource, record["namespaced"], namespace, access, detail=True)
    res = await access.api_request("DELETE", f"{path}/{name}")
    await _invalidate_cluster_caches(access)
    return res


async def _resolve_apply_target(access, doc: dict, default_ns: str) -> tuple[str, dict, bool]:
    doc = copy.deepcopy(doc)
    api_version = str(doc.get("apiVersion") or "").strip()
    kind = str(doc.get("kind") or "").strip()
    meta = dict(_object(doc.get("metadata")))
    name = str(meta.get("name") or "").strip()
    if not api_version or not kind or not name:
        raise HTTPException(422, "Each manifest document must specify apiVersion, kind, and metadata.name.")
    if "/" in api_version:
        group, version = api_version.split("/", 1)
    else:
        group, version = "core", api_version
    disc = _definitions(await access.api_request("GET", _group_path(group, version)), group, version)
    match = next((r for r in disc if r["kind"] == kind), None)
    if not match:
        raise HTTPException(404, f"Kubernetes resource {api_version} {kind} was not found on this cluster.")
    is_namespaced = bool(match["namespaced"])
    ns = str(meta.get("namespace") or default_ns or "default").strip()
    if is_namespaced:
        meta["namespace"] = ns
        doc["metadata"] = meta
        base = _group_path(group, version) + f"/namespaces/{ns}/{match['resource']}"
    else:
        meta.pop("namespace", None)
        doc["metadata"] = meta
        base = _group_path(group, version) + f"/{match['resource']}"
    return base, doc, is_namespaced


@cluster_router.post("/resources/apply")
async def apply_resources(body: ApplyYamlRequest, access=Depends(get_cluster_access)):
    _require_connector(access)
    try:
        docs = [d for d in yaml.safe_load_all(body.yaml) if isinstance(d, dict)]
    except yaml.YAMLError as exc:
        raise HTTPException(422, f"Invalid YAML manifest: {exc}") from None
    if not docs:
        raise HTTPException(422, "Provide at least one valid Kubernetes YAML manifest.")
    if len(docs) > 20:
        raise HTTPException(422, "A maximum of 20 documents can be applied in one request.")
    eff = _access_eff(access)
    cname = _access_cluster_name(access)
    resolved_targets = []
    for doc in docs:
        col_path, norm, is_namespaced = await _resolve_apply_target(access, dict(doc), body.default_namespace)
        res_name = col_path.rsplit("/", 1)[-1]
        res_ns = _object(norm.get("metadata")).get("namespace") if is_namespaced else None
        can_create = True
        can_edit = True
        if eff is not None:
            if not is_namespaced and is_namespace_restricted(eff, cname):
                raise HTTPException(
                    403,
                    f"Cluster-scoped resource '{res_name}' is not permitted under namespace-restricted access.",
                )
            can_create = can_k8s_permission(eff, cname, res_ns, res_name, "create")
            can_edit = can_k8s_permission(eff, cname, res_ns, res_name, "edit")
            if not (can_create or can_edit):
                require_k8s_permission(eff, cname, res_ns, res_name, "create")
        resolved_targets.append((col_path, norm, res_name, res_ns, can_create, can_edit))

    applied = []
    for col_path, norm, res_name, res_ns, can_create, can_edit in resolved_targets:
        name = norm["metadata"]["name"]
        if not can_create:
            # Caller may edit existing resources, but cannot create new ones
            require_k8s_permission(eff, cname, res_ns, res_name, "edit")
            existing = await access.api_request("GET", f"{col_path}/{name}")
            rv = _object(existing.get("metadata")).get("resourceVersion")
            if rv:
                norm["metadata"]["resourceVersion"] = rv
            res = await access.api_request("PUT", f"{col_path}/{name}", json=norm)
            action = "updated"
        else:
            try:
                res = await access.api_request("POST", col_path, json=norm)
                action = "created"
            except HTTPException as exc:
                if exc.status_code == 409:
                    if eff is not None and not can_edit:
                        require_k8s_permission(eff, cname, res_ns, res_name, "edit")
                    existing = await access.api_request("GET", f"{col_path}/{name}")
                    rv = _object(existing.get("metadata")).get("resourceVersion")
                    if rv:
                        norm["metadata"]["resourceVersion"] = rv
                    res = await access.api_request("PUT", f"{col_path}/{name}", json=norm)
                    action = "updated"
                else:
                    raise
        rmeta = _object(res.get("metadata"))
        applied.append({
            "kind": res.get("kind"),
            "name": rmeta.get("name"),
            "namespace": rmeta.get("namespace"),
            "action": action,
        })
    await _invalidate_cluster_caches(access)
    return {"applied": applied}


class EphemeralContainerRequest(BaseModel):
    image: str
    targetContainer: Optional[str] = None
    namePrefix: str = "debugger"
    command: Optional[list[str]] = None


@cluster_router.post("/pods/{namespace}/{pod}/ephemeral-containers")
async def create_ephemeral_container(
    namespace: str,
    pod: str,
    body: EphemeralContainerRequest,
    access=Depends(get_cluster_access),
):
    _require_connector(access)
    namespace = _namespace(access, namespace)
    _validated(pod, _dns(pod), "pod name")
    eff = _access_eff(access)
    if eff is not None:
        require_k8s_permission(eff, _access_cluster_name(access), namespace, "pods/ephemeralcontainers", "edit")
    image = (body.image or "").strip()
    if not image or len(image) > 512 or not IMAGE_REF_RE.fullmatch(image):
        raise HTTPException(422, "Invalid container image reference.")
    prefix = (body.namePrefix or "debugger").strip()
    if not _string(prefix, _LABEL) or len(prefix) > 48:
        raise HTTPException(422, "Invalid ephemeral container namePrefix.")
    target = body.targetContainer.strip() if isinstance(body.targetContainer, str) and body.targetContainer.strip() else None
    if target is not None:
        _validated(target, _string(target, _LABEL), "targetContainer")
    if body.command is not None:
        if not isinstance(body.command, list) or not (1 <= len(body.command) <= 32):
            raise HTTPException(422, "Command must contain between 1 and 32 arguments.")
        for arg in body.command:
            if not isinstance(arg, str) or not (1 <= len(arg) <= 512) or not all(c.isprintable() for c in arg):
                raise HTTPException(422, "Command arguments must be printable strings of length 1..512.")

    pod_path = f"/api/v1/namespaces/{namespace}/pods/{pod}"
    pod_obj = await access.api_request("GET", pod_path)
    spec = _object(pod_obj.get("spec"))
    existing_names = {
        c.get("name")
        for key in ("containers", "initContainers", "ephemeralContainers")
        for c in _array(spec.get(key))
        if isinstance(c, dict) and c.get("name")
    }
    container_name = ""
    for _ in range(8):
        cand = f"{prefix}-{secrets.token_hex(2)}"
        if cand not in existing_names:
            container_name = cand
            break
    if not container_name:
        container_name = f"{prefix[:40]}-{secrets.token_hex(4)}"

    ec_entry: dict[str, Any] = {
        "name": container_name,
        "image": image,
        "imagePullPolicy": "IfNotPresent",
        "stdin": True,
        "tty": True,
    }
    if target:
        ec_entry["targetContainerName"] = target
    if body.command:
        ec_entry["command"] = list(body.command)

    existing_ephem = list(_array(spec.get("ephemeralContainers")))
    patch_body = {"spec": {"ephemeralContainers": existing_ephem + [ec_entry]}}
    await access.api_request(
        "PATCH",
        f"{pod_path}/ephemeralcontainers",
        json=patch_body,
        content_type="application/strategic-merge-patch+json",
    )
    await _invalidate_cluster_caches(access)
    return {"name": container_name, "image": image, "targetContainerName": target}


_EXEC_TICKETS = _BackedOrderedDict("exec_ticket:")


@cluster_router.post("/pods/{namespace}/{pod}/exec-ticket")
async def create_pod_exec_ticket(
    namespace: str,
    pod: str,
    container: Optional[str] = None,
    shell: str = "bash",
    access=Depends(get_cluster_access),
):
    _require_connector(access)
    _validated(namespace, _string(namespace, _LABEL), "namespace")
    _validated(pod, _dns(pod), "pod name")
    eff = _access_eff(access)
    if eff is not None:
        require_k8s_permission(eff, _access_cluster_name(access), namespace, "pods/exec", "exec")
    ticket = secrets.token_urlsafe(32)
    payload = {
        "user_email": access.user_email,
        "org_id": getattr(access, "org_id", None),
        "issuer": access.issuer,
        "account_id": access.account_id,
        "region": access.region,
        "cluster_name": access.cluster_name,
        "namespace": namespace,
        "pod": pod,
        "container": container,
        "shell": "sh" if shell == "sh" else "bash",
        "exp": time.time() + 25.0,
    }
    await get_cache().set(f"exec_ticket:{ticket}", payload, 25.0)
    return {"ticket": ticket, "expiresIn": 25}


def _fn_accepts_org_id(fn: Any) -> bool:
    target = getattr(fn, "side_effect", None) or fn
    try:
        sig = inspect.signature(target)
        return "org_id" in sig.parameters or any(
            p.kind == inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values()
        )
    except (TypeError, ValueError):
        return False


async def _build_access_for_org(
    user_email: str,
    issuer: str,
    account_id: str,
    region: str,
    cluster_name: str,
    expires_at: Optional[int] = None,
    org_id: Optional[str] = None,
):
    if org_id is not None and _fn_accepts_org_id(build_connector_cluster_access):
        return await build_connector_cluster_access(
            user_email, issuer, account_id, region, cluster_name, expires_at, org_id=org_id
        )
    return await build_connector_cluster_access(
        user_email, issuer, account_id, region, cluster_name, expires_at
    )


async def _list_clusters_for_org(
    user_email: str,
    *,
    refresh: bool = False,
    org_id: Optional[str] = None,
) -> list[dict]:
    if org_id is not None and _fn_accepts_org_id(ca._list_connector_clusters):
        return await ca._list_connector_clusters(user_email, refresh=refresh, org_id=org_id)
    return await ca._list_connector_clusters(user_email, refresh=refresh)


@cluster_router.websocket("/pods/{namespace}/{pod}/exec")
async def pod_exec_ws(account_id: str, region: str, cluster_name: str, namespace: str, pod: str, ws: WebSocket):
    offers = ws.scope.get("subprotocols", [])
    ticket = offers[1][7:] if len(offers) == 2 and offers[0] == "tesserak.terminal.v1" and offers[1].startswith("ticket.") else None
    meta = await get_cache().pop_once(f"exec_ticket:{ticket}") if ticket else None
    if (
        not isinstance(meta, dict)
        or meta.get("account_id") != account_id
        or meta.get("region") != region
        or meta.get("cluster_name") != cluster_name
        or meta.get("namespace") != namespace
        or meta.get("pod") != pod
        or float(meta.get("exp") or 0) <= time.time()
    ):
        await ws.close(code=1008)
        return

    access = await _build_access_for_org(
        meta["user_email"],
        meta["issuer"],
        account_id,
        region,
        cluster_name,
        org_id=meta.get("org_id"),
    )
    eff = _access_eff(access)
    if eff is not None and not can_k8s_permission(eff, cluster_name, namespace, "pods/exec", "exec"):
        await ws.close(code=1008)
        return
    conn_ctx = await access.eks_connection()
    await relay_k8s_exec(
        ws,
        endpoint=access.endpoint,
        tls_context=conn_ctx.tls,
        bearer_token=conn_ctx.token,
        namespace=namespace,
        pod_name=pod,
        shell=meta["shell"],
        container=meta.get("container"),
    )


# --- Consolidated Fleet Summary & Background Overview Refresher ---

_ACTIVE_FLEET_MAX_USERS = 64
_ACTIVE_FLEET_WINDOW_SECONDS = 900.0
_ACTIVE_FLEET_USERS: "OrderedDict[str, tuple[float, str, str, Optional[str]]]" = OrderedDict()
_OVERVIEW_REFRESH_INTERVAL_SECONDS = 60.0
_OVERVIEW_REFRESHER_TASK: Optional[asyncio.Task] = None
_OVERVIEW_REFRESHER_STOP: Optional[asyncio.Event] = None


def _record_active_fleet_user(user_email: str, issuer: str, org_id: Optional[str] = None) -> None:
    clean = (user_email or "").strip().lower()
    if not clean:
        return
    clean_org = org_id.strip() if org_id else None
    key = f"{clean_org}:{clean}" if clean_org else clean
    now_mono = time.monotonic()
    _ACTIVE_FLEET_USERS[key] = (now_mono, clean, issuer or "urn:tesserak:connector", clean_org)
    _ACTIVE_FLEET_USERS.move_to_end(key)
    while len(_ACTIVE_FLEET_USERS) > _ACTIVE_FLEET_MAX_USERS:
        _ACTIVE_FLEET_USERS.popitem(last=False)


@router.get("/api/kubernetes/fleet-summary")
async def fleet_summary(request: Request, response: Response, refresh: bool = False):
    response.headers["Cache-Control"] = "private, no-store"
    sem = asyncio.Semaphore(6)

    if os.environ.get("TESSERAK_CLUSTER_ACCESS_FILE"):
        principal = await ca._verified_principal(request)
        records = await asyncio.to_thread(ca._bindings)
        ca._live(principal.expires_at)
        owned = [b for (owner, _), b in sorted(records.items()) if owner == principal.subject]

        async def _enrolled_entry(b):
            async with sem:
                acc = ClusterAccess(b, principal.expires_at)
                key = (acc.subject, acc.cluster_arn, acc.namespace)
                was_cached = (not refresh) and (key in _SUMMARY_CACHE)
                try:
                    summ = await cluster_summary(refresh=refresh, access=acc)
                    err = None
                except HTTPException as exc:
                    summ = None
                    err = f"{exc.status_code} {exc.detail}"
                except Exception as exc:
                    summ = None
                    err = f"500 {exc}"
                return {
                    "accountId": b.account,
                    "region": b.region,
                    "name": b.name,
                    "accessMode": "read",
                    "namespace": b.namespace,
                    "status": "ACTIVE",
                    "version": (summ or {}).get("version") or "",
                    # Empty on this path: an access-enrolled binding carries no
                    # describe_cluster call and so no control plane version. The
                    # caller falls back to `version`, which is the kubelet's, and an
                    # upgrade offered from that is one hop too eager. Better to send
                    # nothing than to send a version that is not the one being
                    # upgraded.
                    "controlPlaneVersion": "",
                    "summary": summ,
                    "summaryError": err,
                    "cached": bool(was_cached and summ is not None),
                }

        items = await asyncio.gather(*(_enrolled_entry(b) for b in owned))
        return {"clusters": list(items), "observed_at": _now()}

    user_email, exp, issuer = await ca._connector_identity(request)
    org_id = await ca._resolve_connector_org_id(request, user_email)
    _record_active_fleet_user(user_email, issuer, org_id=org_id)
    clusters = await _list_clusters_for_org(user_email, refresh=refresh, org_id=org_id)
    if org_id is not None and user_email:
        try:
            eff = await asyncio.to_thread(resolve_effective_permissions, org_id, user_email, db=get_db())
        except Exception as exc:
            raise HTTPException(503, "RBAC policy resolution unavailable.") from exc
        clusters = [c for c in clusters if _has_cluster_k8s_view(eff, str(c.get("name") or ""))]
    cache = get_cache()

    async def _connector_entry(c: dict[str, Any]) -> dict[str, Any]:
        async with sem:
            acct = c["accountId"]
            reg = c["region"]
            cname = c["name"]
            was_cached = False
            try:
                access = await _build_access_for_org(
                    user_email, issuer, acct, reg, cname, exp, org_id=org_id
                )
                if not refresh:
                    scope = _caller_scope(access)
                    s_key = f"ce:summary:{access.cluster_arn}:{scope}:{access.namespace or '*'}"
                    was_cached = (await cache.get(s_key)) is not None
                summ = await cluster_summary(refresh=refresh, access=access)
                err = None
            except HTTPException as exc:
                summ = None
                err = f"{exc.status_code} {exc.detail}"
            except Exception as exc:
                summ = None
                err = f"500 {exc}"
            return {
                "accountId": acct,
                "region": reg,
                "name": cname,
                "accessMode": c.get("accessMode") or "admin",
                "namespace": c.get("namespace"),
                "status": c.get("status") or "UNKNOWN",
                # `version` prefers the collector's summary, whose version is the
                # KUBELET's gitVersion, and the two disagree for a while after every
                # upgrade. Anything that decides whether a control plane upgrade is
                # available must read `controlPlaneVersion` instead, or it compares
                # the kubelet against the catalog. Verified live 2026-12-14: both
                # fleet rows returned payloadVersion === summaryVersion, so this field
                # carried no information the summary did not already carry.
                "version": (summ or {}).get("version") or c.get("version") or "",
                "controlPlaneVersion": c.get("version") or "",
                "summary": summ,
                "summaryError": err,
                "cached": bool(was_cached and summ is not None),
            }

    items = await asyncio.gather(*(_connector_entry(c) for c in clusters))
    return {"clusters": list(items), "observed_at": _now()}


class ClusterOverviewRefresher:
    """Periodic background summary warmer for recently active connector users."""

    def __init__(self, interval_seconds: float = _OVERVIEW_REFRESH_INTERVAL_SECONDS) -> None:
        self.interval_seconds = float(interval_seconds)

    async def refresh_once(self) -> None:
        if os.environ.get("TESSERAK_CLUSTER_ACCESS_FILE") or os.environ.get("TESSERAK_DISABLE_BG_REFRESH") == "1":
            return
        now_mono = time.monotonic()
        stale_keys = [
            k for k, entry in list(_ACTIVE_FLEET_USERS.items())
            if (now_mono - entry[0]) > _ACTIVE_FLEET_WINDOW_SECONDS
        ]
        for k in stale_keys:
            _ACTIVE_FLEET_USERS.pop(k, None)
        active = [(entry[1], entry[2], entry[3]) for entry in list(_ACTIVE_FLEET_USERS.values())]
        if not active:
            return
        sem = asyncio.Semaphore(4)
        for user_email, issuer, org_id in active:
            try:
                clusters = await _list_clusters_for_org(user_email, refresh=False, org_id=org_id)
            except Exception:
                continue

            async def _warm_one(
                c: dict[str, Any],
                em: str = user_email,
                iss: str = issuer,
                oid: Optional[str] = org_id,
            ) -> None:
                async with sem:
                    try:
                        acc = await _build_access_for_org(
                            em, iss, c["accountId"], c["region"], c["name"], org_id=oid
                        )
                        await cluster_summary(refresh=True, access=acc)
                    except Exception:
                        pass

            if clusters:
                await asyncio.gather(*(_warm_one(c) for c in clusters), return_exceptions=True)

    async def run_loop(self, stop_event: asyncio.Event) -> None:
        while not stop_event.is_set():
            try:
                await asyncio.wait_for(stop_event.wait(), timeout=self.interval_seconds)
                break
            except asyncio.TimeoutError:
                pass
            try:
                await self.refresh_once()
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                logger.warning("ClusterOverviewRefresher iteration failed: %s", exc)


_OVERVIEW_REFRESHER = ClusterOverviewRefresher()


async def startup_overview_refresher() -> None:
    global _OVERVIEW_REFRESHER_TASK, _OVERVIEW_REFRESHER_STOP
    if os.environ.get("TESSERAK_CLUSTER_ACCESS_FILE") or os.environ.get("TESSERAK_DISABLE_BG_REFRESH") == "1":
        _OVERVIEW_REFRESHER_TASK = None
        _OVERVIEW_REFRESHER_STOP = None
        return
    if _OVERVIEW_REFRESHER_TASK is not None and not _OVERVIEW_REFRESHER_TASK.done():
        return
    _OVERVIEW_REFRESHER_STOP = asyncio.Event()
    _OVERVIEW_REFRESHER_TASK = asyncio.create_task(_OVERVIEW_REFRESHER.run_loop(_OVERVIEW_REFRESHER_STOP))


async def shutdown_overview_refresher() -> None:
    global _OVERVIEW_REFRESHER_TASK, _OVERVIEW_REFRESHER_STOP
    if _OVERVIEW_REFRESHER_STOP is not None:
        _OVERVIEW_REFRESHER_STOP.set()
    if _OVERVIEW_REFRESHER_TASK is not None:
        _OVERVIEW_REFRESHER_TASK.cancel()
        try:
            await _OVERVIEW_REFRESHER_TASK
        except BaseException:
            pass
    _OVERVIEW_REFRESHER_TASK = None
    _OVERVIEW_REFRESHER_STOP = None


router.include_router(cluster_router)
