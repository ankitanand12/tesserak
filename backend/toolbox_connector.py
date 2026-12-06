"""Native AWS EKS Connector cluster terminal manager (pod manifest template, presets, 5m idle expiry)."""
from __future__ import annotations

import asyncio
import copy
import hashlib
import inspect
import logging
import os
import re
import secrets
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Optional

import yaml
from fastapi import HTTPException, Request, Response, WebSocket
from fastapi.responses import JSONResponse
from sqlalchemy import Boolean, Column, Float, JSON, String, inspect as sa_inspect, select, text
from sqlalchemy.orm import DeclarativeBase, Session

from cluster_access import build_connector_cluster_access, get_connector_cluster_access
from db import MetadataCacheRecord, get_db
from k8s_ws import TERMINAL_SUBPROTOCOL, relay_k8s_exec
from rbac_policy import (
    can_k8s_permission,
    compile_k8s_rbac_rules,
    filter_allowed_namespaces,
    is_namespace_restricted,
    require_k8s_permission,
)

log = logging.getLogger("tesserak.toolbox.connector")
_OPTIONS_CACHE: dict[str, tuple[float, tuple[list[str], list[str]]]] = {}
_OPTIONS_MEM_TTL = 120.0
_OPTIONS_DB_TTL = 600.0
_ACTIVITY_TIMESTAMPS: dict[str, float] = {}
_SESSION_SNAP_CACHE: dict[str, tuple[float, dict[str, Any]]] = {}
_ACTIVITY_DB_DEBOUNCE_SECONDS = 10.0
_SNAP_CACHE_TTL_SECONDS = 5.0

IDLE_TIMEOUT_SECONDS = 300  # 5 minutes inactivity expiration (starts once pod is ready/interactive)
HARD_TIMEOUT_SECONDS = 3600
START_TIMEOUT_SECONDS = 900  # Allow up to 15 minutes for node provisioning and image pulls
TICKET_TTL_SECONDS = 25
DEAD_STATUSES = {"ended", "expired", "failed"}

CONTAINER_NAME = "tesserak-debug-terminal"
MANAGED_LABEL = "toolbox.tesserak.io/managed"
SESSION_LABEL = "toolbox.tesserak.io/session"
DNS_LABEL_RE = re.compile(r"^[a-z0-9](?:[-a-z0-9]{0,61}[a-z0-9])?\Z")
NODE_NAME_RE = re.compile(r"^[a-z0-9](?:[-a-z0-9.]{0,251}[a-z0-9])?\Z")
IMAGE_REF_RE = re.compile(
    r"^[a-z0-9]+(?:[._-][a-z0-9]+)*(?::[0-9]+)?(?:/[a-z0-9]+(?:[._-][a-z0-9]+)*)*(?::[A-Za-z0-9_][A-Za-z0-9._-]{0,127}|@sha256:[a-f0-9]{64})?\Z"
)

MANIFEST_TEMPLATE_PATH = Path(__file__).resolve().parent / "toolbox" / "pod_manifest.yaml"

DEFAULT_PRESETS = [
    {
        "id": "ubuntu",
        "label": "Ubuntu: Kubernetes utilities",
        "description": "Contains kubectl, helm, curl, git, busybox, wget, jq, nslookup, telnet on Ubuntu OS",
        "image": "quay.io/devtron/ubuntu-k8s-utils:latest",
        "defaultShell": "bash",
        "available": True,
        "reason": None,
    },
    {
        "id": "alpine",
        "label": "Alpine: Kubernetes utilities",
        "description": "Contains kubectl, helm, curl, git, busybox, wget, jq, nslookup, telnet on Alpine OS",
        "image": "quay.io/devtron/alpine-k8s-utils:latest",
        "defaultShell": "sh",
        "available": True,
        "reason": None,
    },
    {
        "id": "centos",
        "label": "CentOS: Kubernetes utilities",
        "description": "Contains kubectl, helm, curl, git, busybox, wget, jq, nslookup, telnet on CentOS",
        "image": "quay.io/devtron/centos-k8s-utils:latest",
        "defaultShell": "bash",
        "available": True,
        "reason": None,
    },
    {
        "id": "netshoot",
        "label": "Alpine: Netshoot",
        "description": "Contains Docker + Kubernetes Network Troubleshooting utilities",
        "image": "quay.io/devtron/alpine-netshoot:latest",
        "defaultShell": "bash",
        "available": True,
        "reason": None,
    },
    {
        "id": "k9s",
        "label": "K9s: Kubernetes CLI",
        "description": "Kubernetes CLI To Manage Your Clusters In Style!",
        "image": "quay.io/devtron/k9s-k8s-utils:latest",
        "defaultShell": "bash",
        "available": True,
        "reason": None,
    },
]


def connector_presets() -> list[dict[str, Any]]:
    presets = [dict(p) for p in DEFAULT_PRESETS]
    custom_img = os.getenv("TESSERAK_TERMINAL_CUSTOM_IMAGE", "").strip()
    if custom_img and IMAGE_REF_RE.fullmatch(custom_img):
        presets.insert(
            0,
            {
                "id": "custom-default",
                "label": "Custom Organization Utilities",
                "description": "Custom cluster terminal Docker image configured via TESSERAK_TERMINAL_CUSTOM_IMAGE",
                "image": custom_img,
                "defaultShell": "bash",
                "available": True,
                "reason": None,
            },
        )
    return presets


def validate_public_image(image: str) -> str:
    clean = (image or "").strip()
    if not clean or len(clean) > 512 or not IMAGE_REF_RE.fullmatch(clean):
        raise HTTPException(
            422,
            "Enter a valid public Docker image reference (for example, quay.io/devtron/ubuntu-k8s-utils:latest or nicolaka/netshoot:latest).",
        )
    return clean


def _digest(token: str) -> str:
    return hashlib.sha256(token.encode("ascii")).hexdigest()


def _iso_from_ts(ts: float) -> str:
    return datetime.fromtimestamp(ts, tz=timezone.utc).isoformat().replace("+00:00", "Z")


def _effective_last_activity(row: "ConnectorSessionRecord") -> float:
    return max(float(row.last_activity), float(_ACTIVITY_TIMESTAMPS.get(row.id, 0.0)))


def _effective_deadline(row: "ConnectorSessionRecord") -> float:
    if row.status == "starting":
        return float(row.created_at) + START_TIMEOUT_SECONDS
    return min(_effective_last_activity(row) + IDLE_TIMEOUT_SECONDS, float(row.hard_deadline))


def _effective_is_expired(row: "ConnectorSessionRecord", now: Optional[float] = None) -> bool:
    ts = now if now is not None else time.time()
    if row.status in DEAD_STATUSES:
        return True
    if row.status == "starting":
        return ts >= float(row.created_at) + START_TIMEOUT_SECONDS
    return ts >= _effective_deadline(row)


def _effective_snapshot(row: "ConnectorSessionRecord", now: Optional[float] = None) -> dict[str, Any]:
    ts = now if now is not None else time.time()
    snap = row.snapshot(ts)
    if row.status not in DEAD_STATUSES and row.status != "starting":
        dl = _effective_deadline(row)
        snap["idleDeadline"] = _iso_from_ts(dl)
        snap["idleDeadlineTs"] = dl
        snap["remainingSeconds"] = max(0, int(dl - ts))
    return snap


def _prune_session_caches(sid: str) -> None:
    _ACTIVITY_TIMESTAMPS.pop(sid, None)
    _SESSION_SNAP_CACHE.pop(sid, None)


class ConnectorBase(DeclarativeBase):
    pass


class ConnectorSessionRecord(ConnectorBase):
    __tablename__ = "connector_terminal_sessions"

    id = Column(String(32), primary_key=True)
    org_id = Column(String(64), nullable=True, index=True)
    user_email = Column(String(255), nullable=False, index=True)
    issuer = Column(String(255), nullable=False)
    account_id = Column(String(32), nullable=False, index=True)
    region = Column(String(64), nullable=False)
    cluster_name = Column(String(128), nullable=False, index=True)
    cluster_arn = Column(String(512), nullable=False)
    namespace = Column(String(63), nullable=False, default="default")
    node = Column(String(253), nullable=True)
    preset_id = Column(String(64), nullable=True)
    image = Column(String(512), nullable=False)
    shell = Column(String(16), nullable=False, default="bash")
    access_level = Column(String(16), nullable=False, default="admin")
    debug_mode = Column(Boolean, nullable=False, default=False)
    pod_name = Column(String(63), nullable=False)
    sa_name = Column(String(63), nullable=False)
    crb_name = Column(String(128), nullable=False)
    pod_uid = Column(String(64), nullable=True)
    status = Column(String(24), nullable=False, default="starting")
    reason = Column(String(512), nullable=True)
    events_json = Column(JSON, nullable=False, default=list)
    manifest_json = Column(JSON, nullable=True)
    rbac_resources_json = Column(JSON, nullable=True)
    policy_fingerprint = Column(String(128), nullable=True)
    ticket_hash = Column(String(64), nullable=True)
    ticket_exp = Column(Float, nullable=True)
    created_at = Column(Float, nullable=False)
    last_activity = Column(Float, nullable=False)
    hard_deadline = Column(Float, nullable=False)
    cleanup_done = Column(Boolean, nullable=False, default=False)

    @property
    def deadline(self) -> float:
        if self.status == "starting":
            return float(self.created_at) + START_TIMEOUT_SECONDS
        return min(float(self.last_activity) + IDLE_TIMEOUT_SECONDS, float(self.hard_deadline))

    def is_expired(self, now: Optional[float] = None) -> bool:
        ts = now if now is not None else time.time()
        if self.status in DEAD_STATUSES:
            return True
        if self.status == "starting":
            return ts >= float(self.created_at) + START_TIMEOUT_SECONDS
        if ts >= self.deadline:
            return True
        return False

    def snapshot(self, now: Optional[float] = None) -> dict[str, Any]:
        ts = now if now is not None else time.time()
        is_starting = self.status == "starting"
        dl = self.deadline
        if is_starting:
            remaining = None
            idle_iso = None
            idle_ts = None
        else:
            remaining = max(0, int(dl - ts)) if self.status not in DEAD_STATUSES else 0
            idle_iso = _iso_from_ts(dl)
            idle_ts = dl
        return {
            "id": self.id,
            "mode": "connector",
            "status": self.status,
            "reason": self.reason,
            "namespace": self.namespace,
            "node": self.node,
            "selectedNode": self.node or "Auto select",
            "preset": self.preset_id,
            "image": self.image,
            "shell": self.shell,
            "accessLevel": self.access_level,
            "debugMode": bool(self.debug_mode),
            "podName": self.pod_name,
            "serviceAccountName": self.sa_name,
            "podUid": self.pod_uid,
            "cleanupPending": self.status in DEAD_STATUSES and not self.cleanup_done,
            "idleSeconds": IDLE_TIMEOUT_SECONDS,
            "idleDeadline": idle_iso,
            "idleDeadlineTs": idle_ts,
            "remainingSeconds": remaining,
            "events": list(self.events_json or []),
            "manifest": self.manifest_json,
        }


def load_base_manifest_template_text() -> str:
    if MANIFEST_TEMPLATE_PATH.exists():
        return MANIFEST_TEMPLATE_PATH.read_text(encoding="utf-8")
    return ""


def render_pod_manifest(
    *,
    sid: str,
    pod_name: str,
    namespace: str,
    sa_name: str,
    image: str,
    preset_id: Optional[str],
    node: Optional[str],
    debug_mode: bool,
    active_deadline_seconds: int = HARD_TIMEOUT_SECONDS,
) -> dict[str, Any]:
    """Render the cluster pod manifest safely from backend/toolbox/pod_manifest.yaml."""
    raw = load_base_manifest_template_text()
    if raw:
        text = (
            raw.replace("{{POD_NAME}}", pod_name)
            .replace("{{NAMESPACE}}", namespace)
            .replace("{{SESSION_ID}}", sid)
            .replace("{{PRESET_ID}}", preset_id or "custom")
            .replace("{{SERVICE_ACCOUNT}}", sa_name)
            .replace("{{ACTIVE_DEADLINE_SECONDS}}", str(active_deadline_seconds))
            .replace("{{CONTAINER_NAME}}", CONTAINER_NAME)
            .replace("{{IMAGE}}", image)
        )
        manifest = yaml.safe_load(text)
    else:
        manifest = {
            "apiVersion": "v1",
            "kind": "Pod",
            "metadata": {
                "name": pod_name,
                "namespace": namespace,
                "labels": {
                    "app.kubernetes.io/managed-by": "tesserak",
                    MANAGED_LABEL: "v1",
                    SESSION_LABEL: sid,
                },
            },
            "spec": {
                "serviceAccountName": sa_name,
                "automountServiceAccountToken": True,
                "restartPolicy": "Never",
                "terminationGracePeriodSeconds": 5,
                "activeDeadlineSeconds": active_deadline_seconds,
                "containers": [
                    {
                        "name": CONTAINER_NAME,
                        "image": image,
                        "imagePullPolicy": "IfNotPresent",
                        "command": ["/bin/sh"],
                        "args": ["-c", "while true; do sleep 600; done;"],
                        "tty": True,
                        "stdin": True,
                        "env": [{"name": "TERM", "value": "xterm-256color"}],
                    }
                ],
            },
        }

    # Always enforce canonical fields via dictionary assignment
    manifest["metadata"]["name"] = pod_name
    manifest["metadata"]["namespace"] = namespace
    manifest["metadata"].setdefault("labels", {}).update({
        "app.kubernetes.io/managed-by": "tesserak",
        MANAGED_LABEL: "v1",
        SESSION_LABEL: sid,
        "tesserak.io/session": sid,
    })
    manifest["spec"]["serviceAccountName"] = sa_name
    if node:
        manifest["spec"]["nodeName"] = node
    else:
        manifest["spec"].pop("nodeName", None)
    container = manifest["spec"]["containers"][0]
    container["name"] = CONTAINER_NAME
    container["image"] = image
    if debug_mode:
        container["securityContext"] = {
            "privileged": True,
            "capabilities": {"add": ["NET_ADMIN", "SYS_PTRACE"]},
        }
    return manifest


_INITIALIZED_ENGINE_ID: Optional[int] = None
_REAPER_TASK: Optional[asyncio.Task] = None
_REAPER_STOP: Optional[asyncio.Event] = None


def _ensure_tables():
    global _INITIALIZED_ENGINE_ID
    engine = get_db().engine
    if _INITIALIZED_ENGINE_ID != id(engine):
        ConnectorBase.metadata.create_all(engine)
        insp = sa_inspect(engine)
        if "connector_terminal_sessions" in insp.get_table_names():
            cols = {c["name"] for c in insp.get_columns("connector_terminal_sessions")}
            if "org_id" not in cols:
                with engine.begin() as conn:
                    conn.execute(text("ALTER TABLE connector_terminal_sessions ADD COLUMN org_id VARCHAR(64)"))
            if "rbac_resources_json" not in cols:
                with engine.begin() as conn:
                    conn.execute(text("ALTER TABLE connector_terminal_sessions ADD COLUMN rbac_resources_json JSON"))
            if "policy_fingerprint" not in cols:
                with engine.begin() as conn:
                    conn.execute(text("ALTER TABLE connector_terminal_sessions ADD COLUMN policy_fingerprint VARCHAR(128)"))
            indexes = insp.get_indexes("connector_terminal_sessions")
            if not any((ix.get("column_names") or []) == ["org_id"] for ix in indexes):
                with engine.begin() as conn:
                    conn.execute(
                        text(
                            "CREATE INDEX IF NOT EXISTS ix_connector_terminal_sessions_org_id "
                            "ON connector_terminal_sessions (org_id)"
                        )
                    )
        _INITIALIZED_ENGINE_ID = id(engine)
    return engine


def _build_access_sync_compat(fn: Any, user_email: str, issuer: str, account_id: str, region: str, cluster_name: str, org_id: Optional[str] = None):
    if org_id is not None:
        target = getattr(fn, "side_effect", None) or fn
        try:
            sig = inspect.signature(target)
            if "org_id" in sig.parameters or any(
                p.kind == inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values()
            ):
                return fn(user_email, issuer, account_id, region, cluster_name, org_id=org_id)
        except (TypeError, ValueError):
            pass
    return fn(user_email, issuer, account_id, region, cluster_name)


def _db_session() -> Session:
    return Session(_ensure_tables())


async def _create_pod_and_rbac(
    access,
    row: ConnectorSessionRecord,
    compiled: Optional[dict[str, Any]] = None,
) -> dict[str, Any]:
    labels = {
        "app.kubernetes.io/managed-by": "tesserak",
        MANAGED_LABEL: "v1",
        SESSION_LABEL: row.id,
        "tesserak.io/session": row.id,
    }
    rbac_descriptors: list[dict[str, Any]] = []
    short = row.id[:10]

    sa_body = {
        "apiVersion": "v1",
        "kind": "ServiceAccount",
        "metadata": {"name": row.sa_name, "namespace": row.namespace, "labels": labels},
    }
    try:
        await access.api_request("POST", f"/api/v1/namespaces/{row.namespace}/serviceaccounts", json=sa_body)
    except HTTPException as exc:
        if exc.status_code != 409:
            raise

    try:
        if compiled is None or compiled.get("isClusterAdmin"):
            role_name = "cluster-admin" if row.access_level == "admin" else "view"
            crb_body = {
                "apiVersion": "rbac.authorization.k8s.io/v1",
                "kind": "ClusterRoleBinding",
                "metadata": {"name": row.crb_name, "labels": labels},
                "subjects": [{"kind": "ServiceAccount", "name": row.sa_name, "namespace": row.namespace}],
                "roleRef": {"apiGroup": "rbac.authorization.k8s.io", "kind": "ClusterRole", "name": role_name},
            }
            created_crb = False
            try:
                await access.api_request("POST", "/apis/rbac.authorization.k8s.io/v1/clusterrolebindings", json=crb_body)
                created_crb = True
            except HTTPException as exc:
                if exc.status_code == 409:
                    created_crb = True
                elif compiled is None:
                    # Fallback gracefully to namespace RoleBinding if cluster-wide ClusterRoleBinding is forbidden
                    rb_body = {
                        "apiVersion": "rbac.authorization.k8s.io/v1",
                        "kind": "RoleBinding",
                        "metadata": {"name": row.crb_name, "namespace": row.namespace, "labels": labels},
                        "subjects": [{"kind": "ServiceAccount", "name": row.sa_name, "namespace": row.namespace}],
                        "roleRef": {"apiGroup": "rbac.authorization.k8s.io", "kind": "ClusterRole", "name": role_name},
                    }
                    try:
                        await access.api_request(
                            "POST", f"/apis/rbac.authorization.k8s.io/v1/namespaces/{row.namespace}/rolebindings", json=rb_body
                        )
                        rbac_descriptors.append({
                            "kind": "RoleBinding",
                            "name": row.crb_name,
                            "namespace": row.namespace,
                            "path": f"/apis/rbac.authorization.k8s.io/v1/namespaces/{row.namespace}/rolebindings/{row.crb_name}",
                        })
                    except HTTPException:
                        pass
                else:
                    raise
            if created_crb:
                rbac_descriptors.append({
                    "kind": "ClusterRoleBinding",
                    "name": row.crb_name,
                    "namespace": None,
                    "path": f"/apis/rbac.authorization.k8s.io/v1/clusterrolebindings/{row.crb_name}",
                })
        elif compiled.get("clusterWide"):
            cr_name = f"tesserak-term-{short}-cr"
            cr_body = {
                "apiVersion": "rbac.authorization.k8s.io/v1",
                "kind": "ClusterRole",
                "metadata": {"name": cr_name, "labels": labels},
                "rules": list(compiled.get("clusterRules") or []),
            }
            try:
                await access.api_request("POST", "/apis/rbac.authorization.k8s.io/v1/clusterroles", json=cr_body)
            except HTTPException as exc:
                if exc.status_code != 409:
                    raise
            rbac_descriptors.append({
                "kind": "ClusterRole",
                "name": cr_name,
                "namespace": None,
                "path": f"/apis/rbac.authorization.k8s.io/v1/clusterroles/{cr_name}",
            })
            crb_body = {
                "apiVersion": "rbac.authorization.k8s.io/v1",
                "kind": "ClusterRoleBinding",
                "metadata": {"name": row.crb_name, "labels": labels},
                "subjects": [{"kind": "ServiceAccount", "name": row.sa_name, "namespace": row.namespace}],
                "roleRef": {"apiGroup": "rbac.authorization.k8s.io", "kind": "ClusterRole", "name": cr_name},
            }
            try:
                await access.api_request("POST", "/apis/rbac.authorization.k8s.io/v1/clusterrolebindings", json=crb_body)
            except HTTPException as exc:
                if exc.status_code != 409:
                    raise
            rbac_descriptors.append({
                "kind": "ClusterRoleBinding",
                "name": row.crb_name,
                "namespace": None,
                "path": f"/apis/rbac.authorization.k8s.io/v1/clusterrolebindings/{row.crb_name}",
            })
        else:
            cluster_rules = list(compiled.get("clusterRules") or [])
            if cluster_rules:
                cr_name = f"tesserak-term-{short}-cr"
                cr_body = {
                    "apiVersion": "rbac.authorization.k8s.io/v1",
                    "kind": "ClusterRole",
                    "metadata": {"name": cr_name, "labels": labels},
                    "rules": cluster_rules,
                }
                try:
                    await access.api_request("POST", "/apis/rbac.authorization.k8s.io/v1/clusterroles", json=cr_body)
                except HTTPException as exc:
                    if exc.status_code != 409:
                        raise
                rbac_descriptors.append({
                    "kind": "ClusterRole",
                    "name": cr_name,
                    "namespace": None,
                    "path": f"/apis/rbac.authorization.k8s.io/v1/clusterroles/{cr_name}",
                })
                crb_body = {
                    "apiVersion": "rbac.authorization.k8s.io/v1",
                    "kind": "ClusterRoleBinding",
                    "metadata": {"name": row.crb_name, "labels": labels},
                    "subjects": [{"kind": "ServiceAccount", "name": row.sa_name, "namespace": row.namespace}],
                    "roleRef": {"apiGroup": "rbac.authorization.k8s.io", "kind": "ClusterRole", "name": cr_name},
                }
                try:
                    await access.api_request("POST", "/apis/rbac.authorization.k8s.io/v1/clusterrolebindings", json=crb_body)
                except HTTPException as exc:
                    if exc.status_code != 409:
                        raise
                rbac_descriptors.append({
                    "kind": "ClusterRoleBinding",
                    "name": row.crb_name,
                    "namespace": None,
                    "path": f"/apis/rbac.authorization.k8s.io/v1/clusterrolebindings/{row.crb_name}",
                })
            ns_rules_map = compiled.get("namespaces") or {}
            for target_ns, ns_rules in ns_rules_map.items():
                if not ns_rules:
                    continue
                role_name = f"tesserak-term-{short}-r"
                rb_name = f"tesserak-term-{short}-rb"
                role_body = {
                    "apiVersion": "rbac.authorization.k8s.io/v1",
                    "kind": "Role",
                    "metadata": {"name": role_name, "namespace": target_ns, "labels": labels},
                    "rules": list(ns_rules),
                }
                try:
                    await access.api_request(
                        "POST", f"/apis/rbac.authorization.k8s.io/v1/namespaces/{target_ns}/roles", json=role_body
                    )
                except HTTPException as exc:
                    if exc.status_code != 409:
                        raise
                rbac_descriptors.append({
                    "kind": "Role",
                    "name": role_name,
                    "namespace": target_ns,
                    "path": f"/apis/rbac.authorization.k8s.io/v1/namespaces/{target_ns}/roles/{role_name}",
                })
                rb_body = {
                    "apiVersion": "rbac.authorization.k8s.io/v1",
                    "kind": "RoleBinding",
                    "metadata": {"name": rb_name, "namespace": target_ns, "labels": labels},
                    "subjects": [{"kind": "ServiceAccount", "name": row.sa_name, "namespace": row.namespace}],
                    "roleRef": {"apiGroup": "rbac.authorization.k8s.io", "kind": "Role", "name": role_name},
                }
                try:
                    await access.api_request(
                        "POST", f"/apis/rbac.authorization.k8s.io/v1/namespaces/{target_ns}/rolebindings", json=rb_body
                    )
                except HTTPException as exc:
                    if exc.status_code != 409:
                        raise
                rbac_descriptors.append({
                    "kind": "RoleBinding",
                    "name": rb_name,
                    "namespace": target_ns,
                    "path": f"/apis/rbac.authorization.k8s.io/v1/namespaces/{target_ns}/rolebindings/{rb_name}",
                })

        row.rbac_resources_json = list(rbac_descriptors)
        with _db_session() as db:
            saved = db.get(ConnectorSessionRecord, row.id)
            if saved:
                saved.rbac_resources_json = list(rbac_descriptors)
                db.commit()

        manifest = render_pod_manifest(
            sid=row.id,
            pod_name=row.pod_name,
            namespace=row.namespace,
            sa_name=row.sa_name,
            image=row.image,
            preset_id=row.preset_id,
            node=row.node,
            debug_mode=bool(row.debug_mode),
        )
        created = await access.api_request("POST", f"/api/v1/namespaces/{row.namespace}/pods", json=manifest)
        return created
    except Exception:
        row.rbac_resources_json = list(rbac_descriptors)
        await _cleanup_k8s_resources(access, row)
        raise


async def _cleanup_k8s_resources(access, row: ConnectorSessionRecord) -> None:
    paths: list[str] = [f"/api/v1/namespaces/{row.namespace}/pods/{row.pod_name}"]
    recorded = list(getattr(row, "rbac_resources_json", None) or [])
    if recorded:
        for item in recorded:
            if isinstance(item, dict) and isinstance(item.get("path"), str) and item["path"]:
                if item["path"] not in paths:
                    paths.append(item["path"])
    else:
        paths.extend([
            f"/apis/rbac.authorization.k8s.io/v1/clusterrolebindings/{row.crb_name}",
            f"/apis/rbac.authorization.k8s.io/v1/namespaces/{row.namespace}/rolebindings/{row.crb_name}",
        ])
    sa_path = f"/api/v1/namespaces/{row.namespace}/serviceaccounts/{row.sa_name}"
    if sa_path not in paths:
        paths.append(sa_path)

    async def _delete_one(path: str) -> None:
        try:
            await access.api_request("DELETE", path)
        except HTTPException as exc:
            if exc.status_code != 404:
                log.debug("Terminal cleanup note for %s (%s): %s", row.id, path, exc.detail)
        except Exception as exc:
            log.debug("Terminal cleanup skipped for %s (%s): %s", row.id, path, exc)

    await asyncio.gather(*(_delete_one(p) for p in paths), return_exceptions=True)


def _format_pod_events(raw_events: list[dict[str, Any]], pod_uid: Optional[str]) -> list[dict[str, Any]]:
    out = []
    for ev in raw_events:
        if not isinstance(ev, dict):
            continue
        inv = ev.get("involvedObject") or {}
        if pod_uid and inv.get("uid") != pod_uid:
            continue
        out.append({
            "type": ev.get("type") or "Normal",
            "reason": ev.get("reason") or "Event",
            "message": ev.get("message") or "",
            "count": ev.get("count") or 1,
            "lastSeen": ev.get("lastTimestamp") or ev.get("eventTime") or (ev.get("metadata") or {}).get("creationTimestamp"),
        })
    return out[-20:]


async def _refresh_pod_state(access, row_id: str) -> Optional[dict[str, Any]]:
    with _db_session() as db:
        row = db.get(ConnectorSessionRecord, row_id)
        if not row:
            return None
        now = time.time()
        if row.status not in DEAD_STATUSES and now >= _effective_deadline(row):
            row.status = "expired"
            row.reason = "Session expired after 5 minutes of inactivity. Click Reconnect or re-open Terminal to start a new pod."
            db.commit()
        if row.status == "starting" and now >= float(row.created_at) + START_TIMEOUT_SECONDS:
            row.status = "failed"
            row.reason = "Timed out waiting for terminal pod to become ready."
            db.commit()
        if row.status in DEAD_STATUSES:
            _prune_session_caches(row_id)
        snap = _effective_snapshot(row, now)
        pod_name, ns, st = row.pod_name, row.namespace, row.status
        pod_uid = row.pod_uid

    if st in DEAD_STATUSES:
        _prune_session_caches(row_id)
        with _db_session() as db:
            r2 = db.get(ConnectorSessionRecord, row_id)
            if r2 and not r2.cleanup_done:
                await _cleanup_k8s_resources(access, r2)
                r2.cleanup_done = True
                db.commit()
                snap = _effective_snapshot(r2, time.time())
        return snap

    try:
        pod = await access.api_request("GET", f"/api/v1/namespaces/{ns}/pods/{pod_name}")
    except HTTPException as exc:
        if exc.status_code == 404:
            with _db_session() as db:
                r2 = db.get(ConnectorSessionRecord, row_id)
                if r2 and r2.status not in DEAD_STATUSES:
                    r2.status = "ended"
                    r2.reason = "Terminal pod was removed from the cluster."
                    r2.cleanup_done = True
                    db.commit()
                    _prune_session_caches(row_id)
                    return _effective_snapshot(r2, time.time())
        return snap

    meta = pod.get("metadata") or {}
    status_obj = pod.get("status") or {}
    phase = status_obj.get("phase") or "Pending"
    uid = meta.get("uid") or pod_uid
    ev_items = []
    if uid:
        try:
            ev_res = await access.api_request(
                "GET",
                f"/api/v1/namespaces/{ns}/events",
                params={"fieldSelector": f"involvedObject.uid={uid}", "limit": 25},
            )
            ev_items = _format_pod_events(ev_res.get("items") or [], uid)
        except Exception:
            ev_items = []

    container_ready = any(
        cs.get("name") == CONTAINER_NAME and cs.get("ready") is True
        for cs in (status_obj.get("containerStatuses") or [])
        if isinstance(cs, dict)
    )
    waiting_reason = None
    for cs in (status_obj.get("containerStatuses") or []):
        w = (cs.get("state") or {}).get("waiting") or {}
        if w.get("reason"):
            waiting_reason = f"{w['reason']}: {w.get('message', '')}".strip(": ")
            break

    with _db_session() as db:
        r2 = db.get(ConnectorSessionRecord, row_id)
        if not r2:
            return snap
        now = time.time()
        r2.pod_uid = uid
        r2.manifest_json = pod
        if ev_items:
            r2.events_json = ev_items
        if r2.status not in DEAD_STATUSES:
            if meta.get("deletionTimestamp") or phase in ("Succeeded", "Failed"):
                r2.status = "ended" if phase == "Succeeded" else "failed"
                r2.reason = waiting_reason or f"Terminal pod exited ({phase})."
                _prune_session_caches(row_id)
            elif phase == "Running" and container_ready:
                if r2.status == "starting":
                    r2.status = "ready"
                    r2.last_activity = now
                r2.reason = None
            else:
                r2.status = "starting"
                r2.reason = waiting_reason or f"Pod phase: {phase}. Waiting for container to be ready..."
        else:
            _prune_session_caches(row_id)
        db.commit()
        return _effective_snapshot(r2, now)


async def _expire_idle_sessions_once() -> None:
    now = time.time()
    mono_now = time.monotonic()
    with _db_session() as db:
        rows = db.scalars(
            select(ConnectorSessionRecord).where(
                ConnectorSessionRecord.cleanup_done.is_(False)
            )
        ).all()
        to_cleanup = []
        for row in rows:
            changed = False
            if row.status not in DEAD_STATUSES:
                if row.status == "starting":
                    if now >= float(row.created_at) + START_TIMEOUT_SECONDS:
                        row.status = "failed"
                        row.reason = "Terminal pod startup timed out."
                        changed = True
                elif now >= _effective_deadline(row):
                    row.status = "expired"
                    row.reason = "Session expired after 5 minutes of inactivity."
                    changed = True
            if row.status in DEAD_STATUSES:
                _prune_session_caches(row.id)
                if not row.cleanup_done:
                    to_cleanup.append((
                        row.id,
                        row.user_email,
                        row.issuer,
                        row.account_id,
                        row.region,
                        row.cluster_name,
                        row.org_id,
                    ))
            if changed:
                db.add(row)
        db.commit()

    for sid, user_email, issuer, account_id, region, cluster_name, row_org_id in to_cleanup:
        try:
            access = await _build_access_sync_compat(
                build_connector_cluster_access, user_email, issuer, account_id, region, cluster_name, org_id=row_org_id
            )
            with _db_session() as db:
                row = db.get(ConnectorSessionRecord, sid)
                if row and not row.cleanup_done:
                    await _cleanup_k8s_resources(access, row)
                    row.cleanup_done = True
                    db.commit()
                    _prune_session_caches(sid)
        except Exception:
            with _db_session() as db:
                row = db.get(ConnectorSessionRecord, sid)
                if row and time.time() - float(row.created_at) > 1800:
                    row.cleanup_done = True
                    db.commit()
                    _prune_session_caches(sid)

    for stale_sid in [k for k, ts in list(_ACTIVITY_TIMESTAMPS.items()) if (now - ts) > HARD_TIMEOUT_SECONDS]:
        _ACTIVITY_TIMESTAMPS.pop(stale_sid, None)
    for stale_sid in [k for k, (cts, _) in list(_SESSION_SNAP_CACHE.items()) if (mono_now - cts) > (_SNAP_CACHE_TTL_SECONDS * 2)]:
        _SESSION_SNAP_CACHE.pop(stale_sid, None)


async def _connector_reaper_loop(stop_event: asyncio.Event) -> None:
    while not stop_event.is_set():
        try:
            await _expire_idle_sessions_once()
        except Exception as exc:
            log.debug("Connector terminal reaper tick skipped: %s", exc)
        try:
            await asyncio.wait_for(stop_event.wait(), timeout=2.0)
        except asyncio.TimeoutError:
            pass


async def startup_connector_toolbox() -> None:
    global _REAPER_TASK, _REAPER_STOP
    await asyncio.to_thread(_ensure_tables)
    if _REAPER_TASK is None or _REAPER_TASK.done():
        _REAPER_STOP = asyncio.Event()
        _REAPER_TASK = asyncio.create_task(_connector_reaper_loop(_REAPER_STOP), name="connector-toolbox-reaper")


async def shutdown_connector_toolbox() -> None:
    global _REAPER_TASK, _REAPER_STOP
    if _REAPER_STOP is not None:
        _REAPER_STOP.set()
    if _REAPER_TASK is not None:
        try:
            await _REAPER_TASK
        except Exception:
            pass
    _REAPER_TASK = None
    _REAPER_STOP = None


async def connector_options(access, *, refresh: bool = False) -> dict[str, Any]:
    ns_list = ["default"]
    node_list: list[str] = []
    loaded_from_cache = False
    org_scope = getattr(access, "org_id", None)
    mem_key = f"{org_scope}::{access.cluster_arn}" if org_scope else str(access.cluster_arn)
    db_key = f"k8s_term_opts::{org_scope}::{access.cluster_arn}" if org_scope else f"k8s_term_opts::{access.cluster_arn}"
    if not refresh:
        mem = _OPTIONS_CACHE.get(mem_key)
        if mem and (time.monotonic() - mem[0]) < _OPTIONS_MEM_TTL:
            ns_list, node_list = list(mem[1][0]), list(mem[1][1])
            loaded_from_cache = True
        else:
            try:
                with get_db().session_scope() as db:
                    cached_row = db.get(MetadataCacheRecord, db_key)
                    if cached_row and isinstance(cached_row.payload_json, dict):
                        ts = float(cached_row.payload_json.get("_ts") or 0)
                        if (time.time() - ts) < _OPTIONS_DB_TTL:
                            ns_cached = cached_row.payload_json.get("namespaces")
                            nodes_cached = cached_row.payload_json.get("nodes")
                            if isinstance(ns_cached, list) and isinstance(nodes_cached, list):
                                ns_list = list(ns_cached) or ["default"]
                                node_list = list(nodes_cached)
                                _OPTIONS_CACHE[mem_key] = (time.monotonic(), (ns_list, node_list))
                                loaded_from_cache = True
            except Exception:
                pass

    if not loaded_from_cache:
        ns_res, node_res = await asyncio.gather(
            access.api_request("GET", "/api/v1/namespaces", params={"limit": 200}),
            access.api_request("GET", "/api/v1/nodes", params={"limit": 200}),
            return_exceptions=True,
        )
        ns_ok = False
        nodes_ok = False
        if isinstance(ns_res, dict):
            ns_names = sorted({
                (i.get("metadata") or {}).get("name")
                for i in (ns_res.get("items") or [])
                if isinstance(i, dict) and (i.get("metadata") or {}).get("name")
            })
            if ns_names:
                ns_list = ns_names
                ns_ok = True
        if isinstance(node_res, dict):
            node_list = sorted({
                (i.get("metadata") or {}).get("name")
                for i in (node_res.get("items") or [])
                if isinstance(i, dict) and (i.get("metadata") or {}).get("name")
            })
            nodes_ok = True
        if ns_ok or nodes_ok:
            _OPTIONS_CACHE[mem_key] = (time.monotonic(), (list(ns_list), list(node_list)))
            try:
                payload = {"_ts": time.time(), "namespaces": ns_list, "nodes": node_list}
                now_iso = datetime.now(timezone.utc).isoformat()
                with get_db().session_scope() as db:
                    existing = db.get(MetadataCacheRecord, db_key)
                    if existing:
                        existing.payload_json = payload
                        existing.updated_at = now_iso
                    else:
                        db.add(MetadataCacheRecord(cache_key=db_key, payload_json=payload, updated_at=now_iso))
            except Exception:
                pass

    active_snap = None
    now = time.time()
    with _db_session() as db:
        stmt = select(ConnectorSessionRecord).where(
            ConnectorSessionRecord.user_email == access.user_email,
            ConnectorSessionRecord.cluster_arn == access.cluster_arn,
        )
        if org_scope is not None:
            stmt = stmt.where(ConnectorSessionRecord.org_id == org_scope)
        rows = db.scalars(stmt.order_by(ConnectorSessionRecord.created_at.desc())).all()
        for row in rows:
            if row.status not in DEAD_STATUSES and not _effective_is_expired(row, now):
                active_snap = _effective_snapshot(row, now)
                break
            if row.status not in DEAD_STATUSES and _effective_is_expired(row, now):
                row.status = "expired"
                row.reason = "Session expired after 5 minutes of inactivity."
                _prune_session_caches(row.id)
        db.commit()

    eff = getattr(access, "effective_permissions", None)
    eff_access_level = "admin"
    if eff is not None:
        cname = getattr(access, "cluster_name", "") or ""
        allowed_exec_ns = filter_allowed_namespaces(eff, cname, ns_list, resource="pods", action="exec")
        if allowed_exec_ns:
            ns_list = allowed_exec_ns
        else:
            ns_list = filter_allowed_namespaces(eff, cname, ns_list, resource="pods", action="view")
        compiled_opt = compile_k8s_rbac_rules(eff, cname, known_namespaces=ns_list)
        eff_access_level = "admin" if compiled_opt.get("isClusterAdmin") else "read"

    return {
        "enabled": True,
        "mode": "connector",
        "reason": None,
        "presets": connector_presets(),
        "namespaces": ns_list,
        "nodes": node_list,
        "shells": ["bash", "sh"],
        "accessLevel": eff_access_level,
        "idleSeconds": IDLE_TIMEOUT_SECONDS,
        "hostingNamespace": "default",
        "manifestTemplateYaml": load_base_manifest_template_text(),
        "activeSession": active_snap,
    }


async def connector_launch(
    access,
    account_id: str,
    region: str,
    cluster_name: str,
    payload: Any,
) -> dict[str, Any]:
    namespace = (payload.namespace or "default").strip()
    if not DNS_LABEL_RE.fullmatch(namespace):
        raise HTTPException(422, "Invalid Kubernetes namespace.")
    node = payload.node.strip() if payload.node else None
    if node and not NODE_NAME_RE.fullmatch(node):
        raise HTTPException(422, "Invalid Kubernetes node name.")

    presets_by_id = {p["id"]: p for p in connector_presets()}
    preset_id = payload.preset
    if preset_id:
        if preset_id not in presets_by_id:
            raise HTTPException(422, f"Unknown terminal preset '{preset_id}'.")
        chosen_preset = presets_by_id[preset_id]
        image = chosen_preset["image"]
        default_shell = chosen_preset.get("defaultShell", "bash")
    else:
        image = validate_public_image(payload.image or "")
        default_shell = "sh" if "alpine" in image.lower() or "busybox" in image.lower() else "bash"

    shell = payload.shell if payload.shell in ("bash", "sh") else default_shell
    eff = getattr(access, "effective_permissions", None)
    current_fp = getattr(eff, "policy_fingerprint", None) if eff is not None else None
    compiled: Optional[dict[str, Any]] = None
    if eff is not None:
        require_k8s_permission(eff, cluster_name, namespace, "pods", "exec")
        needs_known_ns = (
            not getattr(eff, "is_cluster_admin", False)
            and (
                is_namespace_restricted(eff, cluster_name)
                or any(
                    ns != "*"
                    for r in (getattr(eff, "allow_rules", []) or [])
                    for ns in (r.get("namespaces") or [])
                )
            )
        )
        known_ns: Optional[list[str]] = None
        if needs_known_ns:
            ns_candidates: set[str] = {namespace}
            org_scope_tmp = getattr(access, "org_id", None)
            mem_key = f"{org_scope_tmp}::{access.cluster_arn}" if org_scope_tmp else str(access.cluster_arn)
            cached_opts = _OPTIONS_CACHE.get(mem_key)
            if cached_opts and cached_opts[1][0]:
                ns_candidates.update(cached_opts[1][0])
            else:
                try:
                    ns_res = await access.api_request("GET", "/api/v1/namespaces", params={"limit": 200})
                    if isinstance(ns_res, dict):
                        for item in ns_res.get("items") or []:
                            n = (item.get("metadata") or {}).get("name") if isinstance(item, dict) else None
                            if isinstance(n, str) and n:
                                ns_candidates.add(n)
                except Exception:
                    pass
            known_ns = sorted(ns_candidates)
        compiled = compile_k8s_rbac_rules(eff, cluster_name, known_namespaces=known_ns)
        if payload.accessLevel == "admin" and not compiled.get("isClusterAdmin"):
            raise HTTPException(
                403,
                "Cluster-admin terminal access requires owner or admin role without deny restrictions.",
            )
        if payload.accessLevel in ("admin", "read"):
            access_level = payload.accessLevel
        else:
            access_level = "admin" if compiled.get("isClusterAdmin") else "read"
    else:
        access_level = payload.accessLevel if payload.accessLevel in ("admin", "read") else "admin"
    debug_mode = bool(payload.debugMode)
    force_new = bool(payload.forceNew)

    now = time.time()
    reuse_id: Optional[str] = None
    stale_to_cleanup: list[str] = []

    org_scope = getattr(access, "org_id", None)
    with _db_session() as db:
        stmt = select(ConnectorSessionRecord).where(
            ConnectorSessionRecord.user_email == access.user_email,
            ConnectorSessionRecord.cluster_arn == access.cluster_arn,
            ~ConnectorSessionRecord.status.in_(list(DEAD_STATUSES)),
        )
        if org_scope is not None:
            stmt = stmt.where(ConnectorSessionRecord.org_id == org_scope)
        existing_rows = db.scalars(stmt).all()
        for r in existing_rows:
            if (
                not force_new
                and not _effective_is_expired(r, now)
                and r.image == image
                and r.namespace == namespace
                and (r.node or None) == node
                and bool(r.debug_mode) == debug_mode
                and r.access_level == access_level
                and (r.policy_fingerprint or None) == current_fp
            ):
                reuse_id = r.id
                if r.shell != shell:
                    r.shell = shell
                    _SESSION_SNAP_CACHE.pop(r.id, None)
            else:
                r.status = "ended"
                r.reason = "Replaced by a new terminal session configuration."
                stale_to_cleanup.append(r.id)
                _prune_session_caches(r.id)
        db.commit()

    if stale_to_cleanup:
        async def _cleanup_stale(old_id: str) -> None:
            with _db_session() as db:
                old_row = db.get(ConnectorSessionRecord, old_id)
                if old_row and not old_row.cleanup_done:
                    await _cleanup_k8s_resources(access, old_row)
                    old_row.cleanup_done = True
                    db.commit()

        await asyncio.gather(*(_cleanup_stale(oid) for oid in stale_to_cleanup), return_exceptions=True)

    if reuse_id:
        refreshed = await _refresh_pod_state(access, reuse_id)
        if refreshed and refreshed["status"] not in DEAD_STATUSES:
            return refreshed

    sid = secrets.token_hex(16)
    short = sid[:10]
    row = ConnectorSessionRecord(
        id=sid,
        org_id=org_scope,
        user_email=access.user_email,
        issuer=access.issuer,
        account_id=account_id,
        region=region,
        cluster_name=cluster_name,
        cluster_arn=access.cluster_arn,
        namespace=namespace,
        node=node,
        preset_id=preset_id,
        image=image,
        shell=shell,
        access_level=access_level,
        debug_mode=debug_mode,
        pod_name=f"tesserak-term-{short}",
        sa_name=f"tesserak-term-sa-{short}",
        crb_name=f"tesserak-term-{short}-rb",
        pod_uid=None,
        policy_fingerprint=current_fp,
        status="starting",
        reason="Creating ephemeral terminal ServiceAccount and Pod...",
        events_json=[{"type": "Normal", "reason": "Requested", "message": f"Provisioning {image} pod in {namespace}.", "count": 1}],
        manifest_json=render_pod_manifest(
            sid=sid,
            pod_name=f"tesserak-term-{short}",
            namespace=namespace,
            sa_name=f"tesserak-term-sa-{short}",
            image=image,
            preset_id=preset_id,
            node=node,
            debug_mode=debug_mode,
        ),
        created_at=now,
        last_activity=now,
        hard_deadline=now + HARD_TIMEOUT_SECONDS,
        cleanup_done=False,
    )
    with _db_session() as db:
        db.add(row)
        db.commit()
        db.refresh(row)

    try:
        created_pod = await _create_pod_and_rbac(access, row, compiled=compiled)
        with _db_session() as db:
            saved = db.get(ConnectorSessionRecord, sid)
            if saved:
                saved.pod_uid = (created_pod.get("metadata") or {}).get("uid")
                saved.manifest_json = created_pod
                saved.rbac_resources_json = list(row.rbac_resources_json or [])
                saved.last_activity = time.time()
                db.commit()
    except Exception as exc:
        with _db_session() as db:
            saved = db.get(ConnectorSessionRecord, sid)
            if saved:
                saved.status = "failed"
                saved.reason = f"Failed to launch pod in cluster: {getattr(exc, 'detail', str(exc))}"
                saved.rbac_resources_json = list(row.rbac_resources_json or [])
                saved.cleanup_done = True
                db.commit()
        _prune_session_caches(sid)
        raise HTTPException(getattr(exc, "status_code", 502), getattr(exc, "detail", str(exc))) from None

    return await _refresh_pod_state(access, sid) or row.snapshot(time.time())


async def connector_status(access, sid: str) -> dict[str, Any]:
    org_scope = getattr(access, "org_id", None)
    with _db_session() as db:
        row = db.get(ConnectorSessionRecord, sid)
        if (
            not row
            or row.user_email != access.user_email
            or row.cluster_arn != access.cluster_arn
            or (org_scope is not None and row.org_id != org_scope)
        ):
            raise HTTPException(404, "Terminal session not found.")
    refreshed = await _refresh_pod_state(access, sid)
    if not refreshed:
        raise HTTPException(404, "Terminal session not found.")
    return refreshed


async def connector_end(access, sid: str) -> dict[str, Any]:
    org_scope = getattr(access, "org_id", None)
    with _db_session() as db:
        row = db.get(ConnectorSessionRecord, sid)
        if (
            not row
            or row.user_email != access.user_email
            or row.cluster_arn != access.cluster_arn
            or (org_scope is not None and row.org_id != org_scope)
        ):
            raise HTTPException(404, "Terminal session not found.")
        row.status = "ended"
        row.reason = "Terminal pod session terminated by operator."
        row.ticket_hash = None
        db.commit()
        _prune_session_caches(sid)
        await _cleanup_k8s_resources(access, row)
        row.cleanup_done = True
        db.commit()
        _prune_session_caches(sid)
        return _effective_snapshot(row, time.time())


async def connector_issue_ticket(access, sid: str, shell: Optional[str] = None) -> dict[str, Any]:
    org_scope = getattr(access, "org_id", None)
    with _db_session() as db:
        chk = db.get(ConnectorSessionRecord, sid)
        if (
            not chk
            or chk.user_email != access.user_email
            or chk.cluster_arn != access.cluster_arn
            or (org_scope is not None and chk.org_id != org_scope)
        ):
            raise HTTPException(404, "Terminal session not found.")
    refreshed = await _refresh_pod_state(access, sid)
    if not refreshed or refreshed["status"] in DEAD_STATUSES:
        raise HTTPException(410, refreshed.get("reason") if refreshed else "Terminal session expired or ended.")
    if refreshed["status"] == "starting":
        raise HTTPException(409, "Terminal pod is still starting up.")
    ticket = secrets.token_urlsafe(32)
    now = time.time()
    with _db_session() as db:
        row = db.get(ConnectorSessionRecord, sid)
        if (
            not row
            or row.user_email != access.user_email
            or row.cluster_arn != access.cluster_arn
            or (org_scope is not None and row.org_id != org_scope)
        ):
            raise HTTPException(404, "Terminal session not found.")
        if shell in ("bash", "sh"):
            row.shell = shell
        eff_dl = _effective_deadline(row)
        row.ticket_hash = _digest(ticket)
        row.ticket_exp = min(now + TICKET_TTL_SECONDS, eff_dl)
        row.last_activity = now
        db.commit()
    _SESSION_SNAP_CACHE.pop(sid, None)
    return {"ticket": ticket, "expiresIn": TICKET_TTL_SECONDS}


async def connector_attach_ws(
    account_id: str,
    region: str,
    cluster_name: str,
    sid: str,
    ws: WebSocket,
) -> None:
    offers = ws.scope.get("subprotocols", [])
    ticket = offers[1][7:] if len(offers) == 2 and offers[0] == TERMINAL_SUBPROTOCOL and offers[1].startswith("ticket.") else None
    if not ticket:
        await ws.close(code=1008)
        return

    now = time.time()
    with _db_session() as db:
        row = db.get(ConnectorSessionRecord, sid)
        if (
            not row
            or row.account_id != account_id
            or row.region != region
            or row.cluster_name != cluster_name
            or row.status in DEAD_STATUSES
            or _effective_is_expired(row, now)
            or not row.ticket_hash
            or not row.ticket_exp
            or now >= float(row.ticket_exp)
            or not secrets.compare_digest(row.ticket_hash, _digest(ticket))
        ):
            await ws.close(code=1008)
            return
        row.ticket_hash = None
        row.ticket_exp = None
        row.last_activity = now
        user_email, issuer = row.user_email, row.issuer
        row_org_id = row.org_id
        pod_name, ns, shell = row.pod_name, row.namespace, row.shell
        db.commit()

    _SESSION_SNAP_CACHE.pop(sid, None)
    last_flush_mono = time.monotonic()
    flush_lock = threading.Lock()

    access = await _build_access_sync_compat(
        build_connector_cluster_access, user_email, issuer, account_id, region, cluster_name, org_id=row_org_id
    )
    eff = getattr(access, "effective_permissions", None)
    if eff is not None and not (
        can_k8s_permission(eff, cluster_name, ns, "pods", "exec")
        and can_k8s_permission(eff, cluster_name, ns, "pods/exec", "exec")
    ):
        await ws.close(code=1008)
        return
    conn_ctx = await access.eks_connection()

    def record_activity() -> None:
        nonlocal last_flush_mono
        ts = time.time()
        _ACTIVITY_TIMESTAMPS[sid] = ts
        mono_now = time.monotonic()
        if (mono_now - last_flush_mono) < _ACTIVITY_DB_DEBOUNCE_SECONDS:
            return
        with flush_lock:
            mono_now = time.monotonic()
            if (mono_now - last_flush_mono) < _ACTIVITY_DB_DEBOUNCE_SECONDS:
                return
            with _db_session() as db:
                cur = db.get(ConnectorSessionRecord, sid)
                if cur and cur.status not in DEAD_STATUSES:
                    latest = _ACTIVITY_TIMESTAMPS.get(sid, ts)
                    cur.last_activity = max(float(cur.last_activity), latest)
                    db.commit()
                    last_flush_mono = mono_now

    def flush_activity() -> None:
        nonlocal last_flush_mono
        ts = _ACTIVITY_TIMESTAMPS.get(sid)
        if ts is None:
            return
        try:
            with flush_lock:
                with _db_session() as db:
                    cur = db.get(ConnectorSessionRecord, sid)
                    if cur and cur.status not in DEAD_STATUSES:
                        latest = _ACTIVITY_TIMESTAMPS.get(sid, ts)
                        if latest > float(cur.last_activity):
                            cur.last_activity = latest
                            db.commit()
                            last_flush_mono = time.monotonic()
        except Exception:
            pass

    def tick_status() -> Optional[dict[str, Any]]:
        ts = time.time()
        mono_now = time.monotonic()
        cached = _SESSION_SNAP_CACHE.get(sid)
        if cached is not None and (mono_now - cached[0]) < _SNAP_CACHE_TTL_SECONDS:
            snap = cached[1]
            if snap["status"] not in DEAD_STATUSES:
                if snap["status"] == "starting":
                    dl = float(snap["created_at"]) + START_TIMEOUT_SECONDS
                else:
                    eff_last = max(float(snap["last_activity"]), float(_ACTIVITY_TIMESTAMPS.get(sid, 0.0)))
                    dl = min(eff_last + IDLE_TIMEOUT_SECONDS, float(snap["hard_deadline"]))
                if ts < dl:
                    return {
                        "type": "status",
                        "status": snap["status"],
                        "idleDeadline": _iso_from_ts(dl),
                        "idleDeadlineTs": dl,
                        "remainingSeconds": max(0, int(dl - ts)),
                    }
            _SESSION_SNAP_CACHE.pop(sid, None)

        with _db_session() as db:
            cur = db.get(ConnectorSessionRecord, sid)
            if not cur:
                _prune_session_caches(sid)
                return {"type": "error", "code": "SESSION_GONE", "message": "Session no longer exists."}
            eff_dl = _effective_deadline(cur)
            if cur.status in DEAD_STATUSES or ts >= eff_dl:
                if cur.status not in DEAD_STATUSES:
                    cur.status = "expired"
                    cur.reason = "Session expired after 5 minutes of inactivity. Re-open or click Terminal to start a new pod."
                    db.commit()
                reason = cur.reason or "Session expired after 5 minutes of inactivity."
                _prune_session_caches(sid)
                return {
                    "type": "error",
                    "code": "IDLE_EXPIRED",
                    "message": reason,
                }
            _SESSION_SNAP_CACHE[sid] = (
                mono_now,
                {
                    "status": cur.status,
                    "reason": cur.reason,
                    "created_at": float(cur.created_at),
                    "last_activity": float(cur.last_activity),
                    "hard_deadline": float(cur.hard_deadline),
                },
            )
            return {
                "type": "status",
                "status": cur.status,
                "idleDeadline": _iso_from_ts(eff_dl),
                "idleDeadlineTs": eff_dl,
                "remainingSeconds": max(0, int(eff_dl - ts)),
            }

    try:
        await relay_k8s_exec(
            ws,
            endpoint=access.endpoint,
            tls_context=conn_ctx.tls,
            bearer_token=conn_ctx.token,
            namespace=ns,
            pod_name=pod_name,
            shell=shell,
            container=CONTAINER_NAME,
            on_user_input=record_activity,
            on_tick_check=tick_status,
            on_disconnect=flush_activity,
        )
    finally:
        flush_activity()
        _SESSION_SNAP_CACHE.pop(sid, None)


def owns_connector_session(sid: str) -> bool:
    try:
        with _db_session() as db:
            return db.get(ConnectorSessionRecord, sid) is not None
    except Exception:
        return False
