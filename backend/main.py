from fastapi import Depends, FastAPI, HTTPException, Header, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse, Response
from typing import List, Optional, Dict, Any, Tuple
from pydantic import BaseModel
import asyncio
import boto3
from botocore.config import Config
from botocore.exceptions import ClientError
from concurrent.futures import ThreadPoolExecutor
import ipaddress
import json
import os
import logging
import re
import shutil
import subprocess
import tempfile
import threading
import time
import urllib.request
import uuid
from pathlib import Path
from dotenv import load_dotenv
from auth import require_auth_if_configured
import aws_oidc
from state_manager import StateManager
from state_management import StateData
from connections import (
    ConnectionManager,
    Connection,
    ConnectionBase,
    ConnectionPublic,
    ConnectionUpdate,
    _bump_pool_epoch,
    format_credential_hint,
    get_boto_client,
    is_host_role_enabled,
    resolve_connection_credentials_sync,
)
import eks_support
from db import AwsCatalogCacheRecord, ClusterMutationRecord, MetadataCacheRecord, get_db
from org_context import TenantContext, resolve_tenant_context, router as org_context_router
from org_portability import router as org_portability_router
from rbac_policy import (
    EffectivePermissions,
    require_k8s_permission,
    require_platform_permission,
    resolve_effective_permissions,
    router as rbac_policy_router,
)
from pipelines_service import (
    _cli_env as _pip_cli_env,
    build_eks_cli_env,
    build_eks_kubeconfig_yaml,
)
from datetime import datetime, timedelta, timezone

# Configure logging
logging.basicConfig(
    level=logging.INFO,
    format='%(asctime)s - %(levelname)s - %(message)s'
)
logger = logging.getLogger(__name__)

load_dotenv()

app = FastAPI(
    title="Tesserak | EKS Cluster Manager",
    description="Multi-dimensional Kubernetes & cloud infrastructure control API",
)

# Initialize PostgreSQL schema and managers
get_db().init_schema()
state_manager = StateManager(base_path="cluster_states")
state_data = StateData()
connection_manager = ConnectionManager(storage_path="connections")

AWS_FAST_CFG = Config(connect_timeout=4, read_timeout=10, retries={"max_attempts": 1})
_EKS_META_CACHE: Dict[str, tuple[float, Any]] = {}
_CLUSTER_LIST_CACHE: Dict[str, tuple[float, List[Any]]] = {}

# In-flight version mutations, keyed on (cluster, component). EKS rejects a second
# update while one is running, but it does so with an error that does not always
# say why, and a customer clicking twice — or a second operator acting on the same
# cluster — should get a clear refusal rather than a race. Held per process; a
# multi-worker deployment needs a shared lock, which is recorded as a known limit
# rather than solved here.
_ACTIVE_MUTATIONS: Dict[str, float] = {}
_MUTATION_LOCK = threading.Lock()


def _claim_mutation(key: str) -> Optional[str]:
    """Claim the mutation slot for `key`, returning a conflict message or None.

    The claim expires after `_MUTATION_TTL_SECONDS`. EKS updates routinely outlast
    any request, so the lock cannot be held for their duration; it exists to stop
    two starts colliding, not to track progress. A stale claim therefore expires
    rather than wedging the cluster permanently.
    """
    now = time.monotonic()
    with _MUTATION_LOCK:
        for k in [k for k, v in _ACTIVE_MUTATIONS.items() if v < now - _MUTATION_TTL_SECONDS]:
            _ACTIVE_MUTATIONS.pop(k, None)
        expires_at = _ACTIVE_MUTATIONS.get(key)
        if expires_at is not None:
            return (
                f"An update is already in progress for this cluster. "
                f"Wait for it to finish (a stale lock clears after {_MUTATION_TTL_SECONDS // 60} minutes)."
            )
        _ACTIVE_MUTATIONS[key] = now + _MUTATION_TTL_SECONDS
    return None


def _release_mutation(key: str) -> None:
    with _MUTATION_LOCK:
        _ACTIVE_MUTATIONS.pop(key, None)


_MUTATION_TTL_SECONDS = 900


def _inflight_update_message(eks: Any, cluster_name: str) -> Optional[str]:
    """Return a refusal if AWS already has an update running for this cluster.

    The process-local slot above only stops two starts colliding within the same
    instant. A click ten seconds later needs this: EKS will reject a second update
    while one runs, but its error does not always say why, and by then the caller
    has already been told the first one started.
    """
    try:
        update_ids = eks.list_updates(name=cluster_name).get("updateIds", []) or []
    except Exception:
        # A read failure must not block an update the user legitimately asked for.
        return None
    for uid in update_ids[:10]:
        try:
            update = eks.describe_update(name=cluster_name, updateId=uid).get("update", {})
        except Exception:
            continue
        if str(update.get("status") or "").lower() == "inprogress":
            kind = update.get("type") or "update"
            return (
                f"An EKS {kind} is already in progress for this cluster "
                f"(update {uid}). Wait for it to finish."
            )
    return None
_LAST_BOTO3_CLIENT = boto3.client
_BOTO_PATCH_LOCK = threading.Lock()
_BACKGROUND_TASKS: set[asyncio.Task[Any]] = set()


def _track_background_task(coro: Any) -> asyncio.Task[Any]:
    task = asyncio.create_task(coro)
    _BACKGROUND_TASKS.add(task)
    task.add_done_callback(_BACKGROUND_TASKS.discard)
    return task


def _utcnow_naive() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


def _sanitize_log_value(val: Any) -> str:
    return str(val or "").replace("\r", " ").replace("\n", " ")


def _strip_chart_version_suffix(val: str) -> str:
    """Strip trailing '-<major>.<minor>...' version suffix in linear time without regex backtracking."""
    n = len(val)
    for idx in range(n):
        if val[idx] == "-" and idx + 1 < n and val[idx + 1].isdigit():
            pos = idx + 1
            while pos < n and val[pos].isdigit():
                pos += 1
            if pos < n and val[pos] == "." and pos + 1 < n and val[pos + 1].isdigit():
                return val[:idx]
    return val


def _pooled_boto_client(
    service: str,
    connection: Any,
    *,
    region: Optional[str] = None,
    config: Optional[Config] = None,
) -> Any:
    global _LAST_BOTO3_CLIENT
    if boto3.client is not _LAST_BOTO3_CLIENT:
        with _BOTO_PATCH_LOCK:
            if boto3.client is not _LAST_BOTO3_CLIENT:
                _LAST_BOTO3_CLIENT = boto3.client
                _bump_pool_epoch()
    target_region = region or getattr(connection, "region", None) or "us-east-1"
    creds = resolve_connection_credentials_sync(
        connection,
        region=target_region,
        connection_manager=connection_manager,
        allow_raw_fallback=True,
    )
    return get_boto_client(
        service,
        access_key=creds.access_key,
        secret_key=creds.secret_key,
        session_token=creds.session_token,
        region=creds.region or target_region,
        config=config or AWS_FAST_CFG,
    )
_COMMUNITY_ADDON_REPOS = {
    "ingress-nginx": {
        "repo": "kubernetes/ingress-nginx",
        "helm_repo_name": "ingress-nginx",
        "helm_repo_url": "https://kubernetes.github.io/ingress-nginx",
        "chart": "ingress-nginx",
        "release": "ingress-nginx",
        "namespace": "ingress-nginx",
        "fallback": ["4.12.1", "4.11.5", "4.11.3", "4.10.6"],
    },
    "external-dns": {
        "repo": "kubernetes-sigs/external-dns",
        "helm_repo_name": "external-dns",
        "helm_repo_url": "https://kubernetes-sigs.github.io/external-dns",
        "chart": "external-dns",
        "release": "external-dns",
        "namespace": "external-dns",
        "fallback": ["0.20.0", "0.19.0", "0.18.0", "0.17.0", "0.16.0"],
    },
    "cert-manager": {
        "repo": "cert-manager/cert-manager",
        "helm_repo_name": "jetstack",
        "helm_repo_url": "https://charts.jetstack.io",
        "chart": "cert-manager",
        "release": "cert-manager",
        "namespace": "cert-manager",
        "set_args": ["crds.enabled=true"],
        "fallback": ["1.19.1", "1.18.2", "1.17.2", "1.16.3", "1.15.3"],
    },
    "metrics-server": {
        "repo": "kubernetes-sigs/metrics-server",
        "helm_repo_name": "metrics-server",
        "helm_repo_url": "https://kubernetes-sigs.github.io/metrics-server",
        "chart": "metrics-server",
        "release": "metrics-server",
        "namespace": "kube-system",
        "fallback": ["3.12.2", "3.12.1", "3.12.0"],
    },
    "argo-cd": {
        "repo": "argoproj/argo-cd",
        "helm_repo_name": "argo",
        "helm_repo_url": "https://argoproj.github.io/argo-helm",
        "chart": "argo-cd",
        "release": "argo-cd",
        "namespace": "argocd",
        "fallback": ["7.8.23", "7.8.13", "7.7.16"],
    },
    "argo-workflow": {
        "repo": "argoproj/argo-workflows",
        "helm_repo_name": "argo",
        "helm_repo_url": "https://argoproj.github.io/argo-helm",
        "chart": "argo-workflows",
        "release": "argo-workflows",
        "namespace": "argo",
        "fallback": ["0.45.10", "0.45.4", "0.42.10"],
    },
    "reloader": {
        "repo": "stakater/Reloader",
        "helm_repo_name": "stakater",
        "helm_repo_url": "https://stakater.github.io/stakater-charts",
        "chart": "reloader",
        "release": "reloader",
        "namespace": "reloader",
        "fallback": ["2.2.21", "1.4.1", "1.3.0", "1.2.1"],
    },
    "cluster-proportional-autoscaler": {
        "repo": "kubernetes-sigs/cluster-proportional-autoscaler",
        "helm_repo_name": "cpa",
        "helm_repo_url": "https://kubernetes-sigs.github.io/cluster-proportional-autoscaler",
        "chart": "cluster-proportional-autoscaler",
        "release": "cluster-proportional-autoscaler",
        "namespace": "kube-system",
        "set_args": ["options.target=deployment/coredns"],
        "fallback": ["1.9.0", "1.8.8", "1.8.6"],
    },
    "cluster-autoscaler": {
        "repo": "kubernetes/autoscaler",
        "helm_repo_name": "autoscaler",
        "helm_repo_url": "https://kubernetes.github.io/autoscaler",
        "chart": "cluster-autoscaler",
        "release": "cluster-autoscaler",
        "namespace": "kube-system",
        "needs_cluster_region": True,
        "fallback": ["9.60.1", "9.46.6", "9.43.2"],
    },
    "karpenter": {
        "repo": "aws/karpenter-provider-aws",
        "oci_chart": "oci://public.ecr.aws/karpenter/karpenter",
        "chart": "karpenter",
        "release": "karpenter",
        "namespace": "karpenter",
        "needs_cluster_name": True,
        "fallback": ["1.3.3", "1.2.4", "1.1.5", "1.0.9"],
    },
    "aws-load-balancer-controller": {
        "repo": "kubernetes-sigs/aws-load-balancer-controller",
        "helm_repo_name": "eks",
        "helm_repo_url": "https://aws.github.io/eks-charts",
        "chart": "aws-load-balancer-controller",
        "release": "aws-load-balancer-controller",
        "namespace": "kube-system",
        "needs_cluster_name": True,
        "fallback": ["1.12.0", "1.11.0", "1.10.1"],
    },
    "grafana-stack": {
        "repo": "prometheus-community/helm-charts",
        "helm_repo_name": "prometheus-community",
        "helm_repo_url": "https://prometheus-community.github.io/helm-charts",
        "chart": "kube-prometheus-stack",
        "release": "grafana-stack",
        "namespace": "monitoring",
        "fallback": ["70.4.2", "69.8.2", "68.4.4"],
    },
    "ops-agent": {
        "repo": None,
        "fallback": ["1.4.2", "1.3.0", "1.2.0"],
    },
    "debug-agent": {
        "repo": None,
        "fallback": ["1.2.0", "1.1.0", "1.0.0"],
    },
}

_ALLOWED_EKS_AMI_TYPES = {
    "amazon-linux-2023/x86_64/standard": "Standard x86_64",
    "amazon-linux-2023/arm64/standard": "Standard ARM64 (Graviton)",
    "amazon-linux-2023/x86_64/nvidia": "NVIDIA GPU (x86_64)",
    "amazon-linux-2023/arm64/nvidia": "NVIDIA GPU (ARM64)",
    "amazon-linux-2023/x86_64/neuron": "AWS Neuron / Inferentia / Trainium (x86_64)",
}

_SSM_AMI_TO_EKS_ENUM = {
    "amazon-linux-2023/x86_64/standard": "AL2023_x86_64_STANDARD",
    "amazon-linux-2023/arm64/standard": "AL2023_ARM_64_STANDARD",
    "amazon-linux-2023/x86_64/nvidia": "AL2023_x86_64_NVIDIA",
    "amazon-linux-2023/arm64/nvidia": "AL2023_ARM_64_NVIDIA",
    "amazon-linux-2023/x86_64/neuron": "AL2023_x86_64_NEURON",
}


def invalidate_cluster_list_cache(
    user_email: Optional[str] = None,
    org_id: Optional[str] = None,
) -> None:
    try:
        from cluster_access import invalidate_connector_fleet_cache
        invalidate_connector_fleet_cache(user_email, org_id=org_id)
    except Exception:
        pass
    if not user_email and not org_id:
        _CLUSTER_LIST_CACHE.clear()
        return
    scopes = []
    if org_id:
        scopes.append(org_id.strip())
    if user_email:
        scopes.append(user_email.strip().lower())
    for clean in scopes:
        prefix = f"{clean}::"
        for key in [k for k in _CLUSTER_LIST_CACHE if k == clean or k.startswith(prefix)]:
            _CLUSTER_LIST_CACHE.pop(key, None)
        _CLUSTER_LIST_CACHE.pop(clean, None)
        try:
            with get_db().session_scope() as session:
                rows = (
                    session.query(MetadataCacheRecord)
                    .filter(MetadataCacheRecord.cache_key.like(f"eks_clusters::{clean}::%"))
                    .all()
                )
                for row in rows:
                    session.delete(row)
        except Exception:
            pass

def get_cors_settings() -> Dict[str, Any]:
    """Build CORS origins and optional regex from CORS_ALLOWED_ORIGINS, FRONTEND_URL, and CORS_ALLOW_ORIGIN_REGEX."""
    origins: List[str] = []
    seen = set()

    def _add_origin(raw: str) -> None:
        cleaned = (raw or "").strip().rstrip("/")
        if cleaned and cleaned not in seen:
            seen.add(cleaned)
            origins.append(cleaned)

    raw_origins = os.getenv(
        "CORS_ALLOWED_ORIGINS",
        "http://localhost:3000,http://127.0.0.1:3000",
    )
    for item in raw_origins.split(","):
        _add_origin(item)

    raw_frontend = os.getenv("FRONTEND_URL", "")
    for item in raw_frontend.split(","):
        _add_origin(item)

    origin_regex = (os.getenv("CORS_ALLOW_ORIGIN_REGEX", "") or "").strip() or None
    return {
        "allow_origins": origins,
        "allow_origin_regex": origin_regex,
    }


_cors_settings = get_cors_settings()
app.add_middleware(
    CORSMiddleware,
    allow_origins=_cors_settings["allow_origins"],
    allow_origin_regex=_cors_settings["allow_origin_regex"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
    expose_headers=["*"],
)


@app.exception_handler(Exception)
async def _unhandled_exception_handler(request: Request, exc: Exception):
    logger.exception("Unhandled backend error on %s %s: %s", request.method, request.url.path, exc)
    return JSONResponse(status_code=500, content={"detail": "Internal server error."})

# AWS client will be created per-request based on the user's credentials


class AddonModel(BaseModel):
    id: str
    name: str
    type: str
    version: Optional[str] = None
    configuration: Optional[dict] = None
    valuesYaml: Optional[str] = None


_HELM_LOCKS_GUARD = threading.Lock()
_HELM_RELEASE_LOCKS: Dict[str, threading.Lock] = {}


def _get_helm_lock(cluster_name: str, release: str) -> threading.Lock:
    key = f"{cluster_name}:{release}"
    with _HELM_LOCKS_GUARD:
        lock = _HELM_RELEASE_LOCKS.get(key)
        if lock is None:
            lock = threading.Lock()
            _HELM_RELEASE_LOCKS[key] = lock
        return lock


_COMMUNITY_ADDON_PRESETS: Dict[str, Dict[str, Any]] = {
    "argo-cd": {
        "presetValuesYaml": (
            "# Expose Argo CD UI on a custom domain via Ingress NGINX\n"
            "configs:\n"
            "  params:\n"
            "    server.insecure: true\n"
            "server:\n"
            "  ingress:\n"
            "    enabled: true\n"
            "    ingressClassName: nginx\n"
            "    hostname: argocd.example.com\n"
            "    # tls: true\n"
            "    # annotations:\n"
            "    #   cert-manager.io/cluster-issuer: letsencrypt-prod\n"
        ),
        "accessHints": [
            "Map your DNS record (argocd.yourdomain.com) to the Ingress NGINX LoadBalancer hostname.",
            'Retrieve initial admin password: kubectl -n argocd get secret argocd-initial-admin-secret -o jsonpath="{.data.password}" | base64 -d',
            "Or preview locally without DNS: kubectl port-forward svc/argo-cd-argocd-server -n argocd 8080:443",
        ],
    },
    "ingress-nginx": {
        "presetValuesYaml": (
            "# Expose Ingress NGINX via internet-facing AWS LoadBalancer\n"
            "controller:\n"
            "  service:\n"
            "    type: LoadBalancer\n"
            "    annotations:\n"
            "      service.beta.kubernetes.io/aws-load-balancer-scheme: internet-facing\n"
        ),
        "accessHints": [
            "Point wildcard/subdomain DNS (CNAME / Route53 Alias) to the External-IP LoadBalancer DNS in Services below.",
        ],
    },
    "cert-manager": {
        "presetValuesYaml": (
            "# Ensure Cert Manager installs CustomResourceDefinitions cleanly\n"
            "crds:\n"
            "  enabled: true\n"
        ),
        "accessHints": [
            "After deployment, apply a ClusterIssuer (e.g. letsencrypt-prod) referencing ingressClassName: nginx.",
        ],
    },
    "cluster-proportional-autoscaler": {
        "presetValuesYaml": (
            "# Scale CoreDNS proportionally with cluster node count\n"
            "options:\n"
            "  target: deployment/coredns\n"
            "config:\n"
            "  linear:\n"
            "    coresPerReplica: 256\n"
            "    nodesPerReplica: 16\n"
            "    min: 2\n"
        ),
        "accessHints": [
            "Required field options.target defaults to deployment/coredns on EKS.",
        ],
    },
}

async def get_compatible_aws_addon_version(eks_client, addon_name: str, eks_version: str, requested_version: str = None) -> str:
    """Return a compatible addon version for the given EKS version, or None if not found."""
    try:
        resp = eks_client.describe_addon_versions(
            addonName=addon_name,
            kubernetesVersion=eks_version
        )
        versions = resp.get('addons', [{}])[0].get('addonVersions', [])
        compatible_versions = [v['addonVersion'] for v in versions if v.get('compatibilities')]
        
        if requested_version and requested_version in compatible_versions:
            return requested_version
        if compatible_versions:
            # Return the latest compatible version
            return compatible_versions[0]
        return None
    except Exception as e:
        return None

def _leading_numeric(text: str) -> str:
    """Return the leading run of digits and dots, discarding any other suffix."""
    out = []
    for ch in text:
        if ch.isdigit() or ch == '.':
            out.append(ch)
        else:
            break
    return ''.join(out)


def parse_version(version_str: str) -> list:
    """Parse a version string into numeric components for sorting.

    Returns four integers ``[major, minor, patch, build]``:

        ``1.31``               -> [1, 31, 0, 0]
        ``v1.30``              -> [1, 30, 0, 0]
        ``3.12.2``             -> [3, 12, 2, 0]
        ``v1.23.3-eksbuild.3`` -> [1, 23, 3, 3]

    A non-numeric suffix (``-eks-534ada4``, ``-rc1``) is discarded rather than
    poisoning the parse. The build number after ``eksbuild.`` is kept as the
    fourth component: EKS add-on releases share one ``MAJOR.MINOR.PATCH`` and
    differ only in build, so dropping it would tie them together again.

    Previously this split on ``.`` without removing the hyphen that precedes
    ``eksbuild.``, so ``int('9-')`` raised and *every* add-on version collapsed
    to ``[0, 0, 0, 0]``. Because a stable sort leaves equal keys in input order,
    the list came back in whatever order the AWS API happened to return it, and
    the first entry was marked ``isLatest`` -- correct only by accident, since
    nothing here actually compared the versions.
    """
    text = (version_str or '').strip().lower()
    # Only a single leading 'v', not every 'v' anywhere in the string.
    if text.startswith('v'):
        text = text[1:]

    build = 0
    if 'eksbuild.' in text:
        before, _, after = text.partition('eksbuild.')
        digits = []
        for ch in after:
            if ch.isdigit():
                digits.append(ch)
            else:
                break
        if digits:
            build = int(''.join(digits))
        text = before

    text = _leading_numeric(text).strip('.')

    try:
        nums = [int(p) for p in text.split('.') if p]
    except ValueError:
        return [0, 0, 0, 0]

    if not nums:
        return [0, 0, 0, 0]

    nums = nums[:4]
    while len(nums) < 4:
        nums.append(0)
    if build:
        nums[3] = build
    return nums

def _fetch_community_addon_versions(addon_id: str) -> List[Dict[str, Any]]:
    cache_key = f"community:{addon_id}"
    cached = _EKS_META_CACHE.get(cache_key)
    if cached and cached[0] > time.monotonic():
        return cached[1]

    cfg = _COMMUNITY_ADDON_REPOS.get(addon_id, {})
    versions_list: List[str] = []
    repo = cfg.get("repo")
    if repo:
        try:
            req = urllib.request.Request(
                f"https://api.github.com/repos/{repo}/releases?per_page=8",
                headers={"Accept": "application/vnd.github+json", "User-Agent": "Tesserak-EKS-Manager"},
            )
            with urllib.request.urlopen(req, timeout=3) as resp:
                releases = json.loads(resp.read().decode())
            for rel in releases:
                if rel.get("draft") or rel.get("prerelease"):
                    continue
                tag = (rel.get("tag_name") or "").strip().lstrip("v")
                # cert-manager / metrics-server tags sometimes carry prefix like "metrics-server-helm-chart-3.12.2"
                if "-v" in tag:
                    tag = tag.rsplit("-v", 1)[-1]
                elif "-" in tag and any(c.isdigit() for c in tag.rsplit("-", 1)[-1]):
                    tail = tag.rsplit("-", 1)[-1]
                    if "." in tail:
                        tag = tail
                if tag and tag not in versions_list and any(ch.isdigit() for ch in tag):
                    versions_list.append(tag)
        except Exception:
            pass

    if not versions_list:
        versions_list = list(cfg.get("fallback", ["1.0.0"]))

    versions_list.sort(key=parse_version, reverse=True)
    formatted = [
        {
            "version": ver,
            "defaultVersion": idx == 0,
            "isLatest": idx == 0,
            "compatibleWithCurrentK8s": True,
        }
        for idx, ver in enumerate(versions_list[:10])
    ]
    _EKS_META_CACHE[cache_key] = (time.monotonic() + 900.0, formatted)
    return formatted


def _get_eks_supported_versions_sync(
    conn: Any,
    region: Optional[str] = None,
    *,
    include_all: bool = False,
) -> Dict[str, Any]:
    """Fetch the EKS version catalog.

    Two audiences share this fetcher with different contracts, so they get different
    cache keys and must not be conflated:

    * ``include_all=False`` (the default) -- "supported versions, newest first".
      This is what provisioning wants: the create-version picker, the create
      default, and the AMI resolver. Passing an ``UNSUPPORTED`` version to
      ``CreateCluster`` fails at AWS, so the picker must never offer one.
    * ``include_all=True`` -- "every version AWS knows about, including the ones
      it has stopped supporting". This is what the support-period display wants,
      because the cluster most in need of a support warning is the one running a
      version AWS no longer supports, and that version is absent from the default
      response.

    Verified 2026-12-12 against the live API in us-east-1:

        includeAll unset  ->  6 versions (1.32-1.37)  STANDARD:3 EXTENDED:3 UNSUPPORTED:0
        includeAll=True   -> 15 versions (1.23-1.37)  STANDARD:3 EXTENDED:3 UNSUPPORTED:9

    The consequence is that the status filter below is a no-op for the default
    path -- AWS already omits ``UNSUPPORTED`` rows before the filter sees them --
    so removing the filter would change nothing. ``includeAll`` is the parameter
    that actually widens the catalog.

    ``latest`` stays correct under both: it is the maximum version, and AWS only
    ever marks *older* versions unsupported, so the newest version is always a
    supported one.
    """
    target_region = region or conn.region or "us-east-1"
    cache_key = f"eks_versions:{'all' if include_all else 'supported'}:{target_region}"
    cached = _EKS_META_CACHE.get(cache_key)
    if cached and cached[0] > time.monotonic():
        return cached[1]

    eks = _pooled_boto_client("eks", conn, region=target_region, config=AWS_FAST_CFG)

    items: List[Dict[str, Any]] = []
    degraded = False
    if hasattr(eks, "describe_cluster_versions"):
        try:
            paginator = eks.get_paginator("describe_cluster_versions")
            paginate_kwargs: Dict[str, Any] = {"clusterType": "eks"}
            if include_all:
                paginate_kwargs["includeAll"] = True
            for page in paginator.paginate(**paginate_kwargs):
                for cv in page.get("clusterVersions", []):
                    # `versionStatus` is the current field; `status` is deprecated
                    # (AWS docs: "This field is deprecated. Use versionStatus
                    # instead"). Read the supported one first so a future drop of
                    # the deprecated field cannot silently empty the catalog.
                    #
                    # Verified 2026-12-12 against the live API: the response returns
                    # UPPER_SNAKE for BOTH fields ('STANDARD_SUPPORT',
                    # 'EXTENDED_SUPPORT'), so either order works today.
                    #
                    # WARNING: the bundled botocore EKS model types
                    # ClusterVersionInformation.status with a kebab-case enum
                    # ('standard-support'), and types Update.params as a plain
                    # string. Both are stale -- the wire returns UPPER_SNAKE for
                    # status, and DescribeUpdate returns params as a list of
                    # {type, value} pairs including Version. Do not treat that model
                    # as a source of truth for values. What the deprecated request
                    # *filter* accepts was never tested here; the model and the
                    # response disagree about it, and nothing below depends on it.
                    status = cv.get("versionStatus") or cv.get("status") or ""
                    if not include_all and status and status not in {"STANDARD_SUPPORT", "EXTENDED_SUPPORT"}:
                        continue
                    ver = cv.get("clusterVersion")
                    if ver:
                        std_end = cv.get("endOfStandardSupportDate")
                        ext_end = cv.get("endOfExtendedSupportDate")
                        items.append(
                            {
                                "version": ver,
                                "status": status or "STANDARD_SUPPORT",
                                "awsDefault": bool(cv.get("defaultVersion", False)),
                                "endOfStandardSupport": std_end.isoformat() if hasattr(std_end, "isoformat") else std_end,
                                "endOfExtendedSupport": ext_end.isoformat() if hasattr(ext_end, "isoformat") else ext_end,
                            }
                        )
        except Exception as exc:
            # A partially-paged result is worse than no result: it cannot tell a
            # healthy version from one that fell off the end of a truncated page.
            # Flag the payload so `classify_version` answers `unknown` on purpose
            # rather than through the missing-dates path, which is indistinguishable
            # from a genuinely dateless entry.
            degraded = True
            logger.warning(f"describe_cluster_versions fallback triggered: {exc}")

    if not items:
        # This fallback rebuilds a version list from add-on compatibility data and
        # carries no support dates at all, so nothing here can produce a support
        # period. Mark it degraded for the same reason as a failed page.
        degraded = True
        av = eks.describe_addon_versions(addonName="vpc-cni")
        seen = set()
        for addon in av.get("addons", []):
            for v in addon.get("addonVersions", []):
                for compat in v.get("compatibilities", []):
                    cv = compat.get("clusterVersion")
                    if cv and cv not in seen:
                        seen.add(cv)
                        items.append({"version": cv, "status": "STANDARD_SUPPORT", "awsDefault": False})

    # Deduplicate and sort newest version first
    dedup: Dict[str, Dict[str, Any]] = {}
    for item in items:
        dedup[item["version"]] = item
    sorted_items = sorted(dedup.values(), key=lambda x: parse_version(x["version"]), reverse=True)
    for idx, item in enumerate(sorted_items):
        item["isLatest"] = idx == 0

    latest_ver = sorted_items[0]["version"] if sorted_items else ""
    payload: Dict[str, Any] = {
        "versions": sorted_items,
        "latest": latest_ver,
        "default": latest_ver,
        "region": target_region,
    }
    if degraded:
        payload["degraded"] = True
    _EKS_META_CACHE[cache_key] = (time.monotonic() + 300.0, payload)
    return payload


async def _resolve_account_connection(
    user_email: str,
    account_id: Optional[str] = None,
    org_id: Optional[str] = None,
) -> Any:
    """Resolve connector strictly scoped to `account_id` when supplied, raising HTTP 400 on miss."""
    conn = (
        await connection_manager.get_connection_for_account(user_email, account_id, org_id=org_id)
        if org_id is not None
        else await connection_manager.get_connection_for_account(user_email, account_id)
    )
    if not conn:
        detail = (
            f"No valid AWS IAM connector found matching AWS account {account_id}."
            if account_id
            else "No valid AWS connection found. Please add AWS credentials in Integrations."
        )
        raise HTTPException(status_code=400, detail=detail)
    return conn


async def _require_platform_scope(tenant: TenantContext, scope: str) -> EffectivePermissions:
    eff = await asyncio.to_thread(resolve_effective_permissions, tenant.org_id, tenant.user_email, db=get_db())
    require_platform_permission(eff, scope)
    return eff


@app.get("/api/aws/eks-versions", dependencies=[Depends(require_auth_if_configured)])
async def get_eks_versions(
    request: Request,
    region: Optional[str] = None,
    account_id: Optional[str] = None,
):
    tenant = await resolve_tenant_context(request, allow_default_email=False)
    await _require_platform_scope(tenant, "clusters:read")
    conn = await connection_manager.get_catalog_connection(tenant.user_email, account_id, org_id=tenant.org_id)
    if not conn:
        raise HTTPException(status_code=400, detail="No valid AWS connection or platform catalog credentials found")
    try:
        result = await asyncio.to_thread(_get_eks_supported_versions_sync, conn, region)
        target_region = region or conn.region or "us-east-1"
        _track_background_task(_warm_ec2_instance_catalog(conn, target_region))
        return result
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Failed to fetch AWS EKS versions: {str(e)}")


def _fetch_all_addon_versions_sync(conn: Any, eks_version: str, region: Optional[str] = None) -> Dict[str, List[Dict[str, Any]]]:
    target_region = region or conn.region or "us-east-1"
    cache_key = f"addons:{target_region}:{eks_version}"
    cached = _EKS_META_CACHE.get(cache_key)
    if cached and cached[0] > time.monotonic():
        return cached[1]

    aws_addons = {
        'vpc-cni': {'name': 'vpc-cni', 'default': 'v1.15.0-eksbuild.2'},
        'coredns': {'name': 'coredns', 'default': 'v1.10.1-eksbuild.1'},
        'kube-proxy': {'name': 'kube-proxy', 'default': f'v{eks_version}-minimal-eksbuild.1'},
        'aws-ebs-csi-driver': {'name': 'aws-ebs-csi-driver', 'default': 'v1.25.0-eksbuild.1'},
        'aws-efs-csi-driver': {'name': 'aws-efs-csi-driver', 'default': 'v1.7.0-eksbuild.1'},
        'aws-fsx-csi-driver': {'name': 'aws-fsx-csi-driver', 'default': 'v1.7.0-eksbuild.1'},
        'eks-pod-identity-agent': {'name': 'eks-pod-identity-agent', 'default': 'v1.0.0-eksbuild.1'},
        'snapshot-controller': {'name': 'snapshot-controller', 'default': 'v8.1.1-eksbuild.1'},
    }

    def _fetch_one(frontend_id: str, addon_info: Dict[str, str]):
        aws_name = addon_info['name']
        eks_client = _pooled_boto_client("eks", conn, region=target_region, config=AWS_FAST_CFG)
        paginator = eks_client.get_paginator('describe_addon_versions')
        all_versions = []
        try:
            for page in paginator.paginate(addonName=aws_name, kubernetesVersion=eks_version):
                if page.get('addons'):
                    all_versions.extend(page['addons'][0].get('addonVersions', []))
            if not all_versions:
                for page in paginator.paginate(addonName=aws_name):
                    if page.get('addons'):
                        all_versions.extend(page['addons'][0].get('addonVersions', []))

            compatible_versions = []
            for version in all_versions:
                for compat in version.get('compatibilities', []):
                    cluster_version = compat.get('clusterVersion', '')
                    if cluster_version == eks_version or eks_version.startswith(cluster_version.split('.')[0] + '.'):
                        compatible_versions.append({
                            'version': version['addonVersion'],
                            'defaultVersion': compat.get('defaultVersion', False),
                            'isLatest': compat.get('isLatest', False),
                            'compatibleWithCurrentK8s': True,
                        })
                        break

            if not compatible_versions:
                compatible_versions.append({
                    'version': addon_info['default'],
                    'defaultVersion': True,
                    'isLatest': True,
                    'compatibleWithCurrentK8s': True,
                })
            else:
                compatible_versions.sort(key=lambda v: parse_version(v['version']), reverse=True)
                compatible_versions[0]['isLatest'] = True

            return frontend_id, compatible_versions
        except Exception as e:
            logger.error(f"Error fetching versions for {aws_name}: {str(e)}")
            return frontend_id, [{
                'version': addon_info['default'],
                'defaultVersion': True,
                'isLatest': True,
                'compatibleWithCurrentK8s': True,
            }]

    addon_versions: Dict[str, List[Dict[str, Any]]] = {}
    with ThreadPoolExecutor(max_workers=len(aws_addons)) as pool:
        for fid, vers in pool.map(lambda kv: _fetch_one(kv[0], kv[1]), aws_addons.items()):
            addon_versions[fid] = vers

    # Also include live Community Add-on versions
    for comm_id in _COMMUNITY_ADDON_REPOS:
        addon_versions[comm_id] = _fetch_community_addon_versions(comm_id)

    _EKS_META_CACHE[cache_key] = (time.monotonic() + 300.0, addon_versions)
    return addon_versions


@app.get("/api/aws/addon-versions/{eks_version}", dependencies=[Depends(require_auth_if_configured)])
async def get_addon_versions(
    eks_version: str,
    request: Request,
    region: Optional[str] = None,
    account_id: Optional[str] = None,
) -> Dict[str, List[Dict[str, Any]]]:
    """Get available versions for AWS & Community EKS addons in parallel."""
    try:
        tenant = await resolve_tenant_context(request, allow_default_email=False)
        await _require_platform_scope(tenant, "clusters:read")
        conn = await connection_manager.get_catalog_connection(tenant.user_email, account_id, org_id=tenant.org_id)
        if not conn:
            raise HTTPException(status_code=400, detail="No active AWS connection or catalog credentials found")
        return await asyncio.to_thread(_fetch_all_addon_versions_sync, conn, eks_version, region)
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error in get_addon_versions: {str(e)}")
        raise HTTPException(status_code=500, detail=str(e))

# --- Add-on IRSA ------------------------------------------------------------
#
# EKS add-ons whose controller calls AWS APIs from inside the cluster need an
# IAM role bound to their Kubernetes ServiceAccount. Without that binding the
# controller falls back to EC2 instance metadata, which a pod cannot always
# reach; the driver's startup probe then fails and the controller crash-loops.
#
# On cluster "tesserak" that left aws-ebs-csi-driver DEGRADED with a
# CrashLoopBackOff controller, and because the add-on's own PodDisruptionBudget
# then reported zero healthy pods it blocked node group drains with
# PodEvictionFailure — on two separate attempts.
#
# Only add-ons that genuinely need this are listed. The add-ons Tesserak
# selects by default (vpc-cni, kube-proxy, coredns) do not, which is why
# cluster creation works without any of this.

_ADDON_IRSA_PROFILES: Dict[str, Dict[str, str]] = {
    "aws-ebs-csi-driver": {
        "serviceAccount": "ebs-csi-controller-sa",
        "namespace": "kube-system",
        "policyArn": "arn:aws:iam::aws:policy/service-role/AmazonEBSCSIDriverPolicy",
        "roleSlug": "ebs-csi-driver",
    },
}

# Amazon Root CA 1. Amazon rotates its root CAs, and a stale thumbprint fails
# trust validation silently rather than raising, so operators can override the
# list without a code change.
_DEFAULT_OIDC_THUMBPRINTS: Tuple[str, ...] = ("06b25927c42a721631c1efd9431e648fa62e1e39",)

_ADDON_ROLE_PREFIX = "TesserakEksAddon"


def _oidc_thumbprint_list() -> List[str]:
    raw = os.getenv("TESSERAK_OIDC_THUMBPRINTS", "")
    thumbs = [t.strip().lower() for t in raw.split(",") if t.strip()]
    return thumbs or list(_DEFAULT_OIDC_THUMBPRINTS)


def _addon_irsa_role_name(cluster_name: str, role_slug: str) -> str:
    slug = re.sub(r"[^A-Za-z0-9]+", "-", (cluster_name or "").strip()).strip("-").lower()[:20] or "cluster"
    return f"{_ADDON_ROLE_PREFIX}-{role_slug}-{slug}"[:64]


def _arn_partition_and_account(cluster_arn: str) -> Tuple[str, str]:
    parts = (cluster_arn or "").split(":")
    partition = parts[1] if len(parts) > 1 and parts[1] else "aws"
    account_id = parts[4] if len(parts) > 4 else ""
    return partition, account_id


def _ensure_oidc_provider_sync(iam_client, oidc_issuer: str, partition: str, account_id: str) -> Optional[str]:
    """Return the IAM OIDC provider ARN for an EKS issuer, creating it if absent."""
    issuer = (oidc_issuer or "").rstrip("/")
    if not issuer:
        return None
    host = issuer.split("://", 1)[-1]
    provider_arn = f"arn:{partition}:iam::{account_id}:oidc-provider/{host}"
    try:
        iam_client.get_open_id_connect_provider(OpenIDConnectProviderArn=provider_arn)
        return provider_arn
    except ClientError as exc:
        if exc.response.get("Error", {}).get("Code") != "NoSuchEntity":
            raise
    iam_client.create_open_id_connect_provider(
        Url=issuer,
        ClientIDList=["sts.amazonaws.com"],
        ThumbprintList=_oidc_thumbprint_list(),
        Tags=[{"Key": "ManagedBy", "Value": "Tesserak"}],
    )
    logger.info("Created IAM OIDC provider %s", _sanitize_log_value(provider_arn))
    return provider_arn


def _ensure_addon_irsa_role_sync(
    iam_client,
    oidc_issuer: str,
    cluster_arn: str,
    cluster_name: str,
    addon_id: str,
) -> Optional[str]:
    """Create (or reuse) the IRSA role an add-on's controller needs, and return its ARN."""
    profile = _ADDON_IRSA_PROFILES.get(addon_id)
    if not profile:
        return None
    partition, account_id = _arn_partition_and_account(cluster_arn)
    if not account_id:
        logger.warning("Cannot build an IRSA role without an account id; skipping %s", _sanitize_log_value(addon_id))
        return None

    provider_arn = _ensure_oidc_provider_sync(iam_client, oidc_issuer, partition, account_id)
    if not provider_arn:
        return None

    role_name = _addon_irsa_role_name(cluster_name, profile["roleSlug"])
    oidc_host = (oidc_issuer or "").rstrip("/").split("://", 1)[-1]
    subject = f"system:serviceaccount:{profile['namespace']}:{profile['serviceAccount']}"
    trust = {
        "Version": "2012-10-17",
        "Statement": [{
            "Effect": "Allow",
            "Principal": {"Federated": provider_arn},
            "Action": "sts:AssumeRoleWithWebIdentity",
            "Condition": {"StringEquals": {
                f"{oidc_host}:aud": "sts.amazonaws.com",
                f"{oidc_host}:sub": subject,
            }},
        }],
    }

    try:
        role_arn = iam_client.get_role(RoleName=role_name)["Role"]["Arn"]
    except ClientError as exc:
        if exc.response.get("Error", {}).get("Code") != "NoSuchEntity":
            raise
        iam_client.create_role(
            RoleName=role_name,
            AssumeRolePolicyDocument=json.dumps(trust),
            Description=f"IRSA role for the {profile['roleSlug']} add-on on cluster {cluster_name}",
            Tags=[{"Key": "ManagedBy", "Value": "Tesserak"}, {"Key": "Cluster", "Value": cluster_name}],
        )
        role_arn = f"arn:{partition}:iam::{account_id}:role/{role_name}"

    try:
        iam_client.attach_role_policy(RoleName=role_name, PolicyArn=profile["policyArn"])
    except ClientError as exc:
        # Re-attaching an already-attached policy is the common case, not a fault.
        if exc.response.get("Error", {}).get("Code") not in ("EntityAlreadyExists", "LimitExceeded"):
            logger.warning(
                "Could not attach %s to %s: %s",
                _sanitize_log_value(profile["policyArn"]),
                _sanitize_log_value(role_name),
                _sanitize_log_value(exc),
            )
    return role_arn


async def install_aws_addon(
    eks_client,
    cluster_name: str,
    addon: AddonModel,
    eks_version: str,
    iam_client: Any = None,
    oidc_issuer: str = "",
    cluster_arn: str = "",
) -> dict:
    """Install an AWS addon in the cluster, checking compatibility first."""
    compatible_version = await get_compatible_aws_addon_version(eks_client, addon.id, eks_version, addon.version)
    if not compatible_version:
        return {"status": "error", "details": f"No compatible version found for {addon.id} with EKS {eks_version}"}

    extra: Dict[str, Any] = {}
    if iam_client is not None and addon.id in _ADDON_IRSA_PROFILES:
        try:
            role_arn = await asyncio.to_thread(
                _ensure_addon_irsa_role_sync, iam_client, oidc_issuer, cluster_arn, cluster_name, addon.id
            )
            if role_arn:
                extra["serviceAccountRoleArn"] = role_arn
        except Exception as exc:
            # Best-effort: a failure here must not abort the install, but it has
            # to be logged or the controller crash-loops with nothing in the
            # Tesserak logs to explain it.
            logger.warning(
                "IRSA setup failed for add-on %s on %s; installing without it: %s",
                _sanitize_log_value(addon.id),
                _sanitize_log_value(cluster_name),
                _sanitize_log_value(exc),
            )

    try:
        response = eks_client.create_addon(
            clusterName=cluster_name,
            addonName=addon.id,
            addonVersion=compatible_version,
            resolveConflicts='OVERWRITE',
            **extra,
        )
        return {"status": "success", "details": response["addon"], "usedVersion": compatible_version}
    except Exception as e:
        return {"status": "error", "details": str(e), "usedVersion": compatible_version}

def _resolve_helm_binary() -> Optional[str]:
    found = shutil.which("helm")
    if found:
        return found
    for candidate in ("/opt/homebrew/bin/helm", "/usr/local/bin/helm"):
        if Path(candidate).exists():
            return candidate
    return None


def _isolated_helm_env(conn: Any, kc_path: Path, region: str, base_dir: Path) -> Dict[str, str]:
    docker_dir = base_dir / "docker"
    cache_dir = base_dir / "helm_cache"
    cfg_dir = base_dir / "helm_config"
    data_dir = base_dir / "helm_data"
    for d in (docker_dir, cache_dir, cfg_dir, data_dir):
        d.mkdir(parents=True, exist_ok=True)
    docker_cfg = docker_dir / "config.json"
    if not docker_cfg.exists():
        docker_cfg.write_text("{}")
    return _pip_cli_env({
        **build_eks_cli_env(conn, kc_path, region),
        "DOCKER_CONFIG": str(docker_dir),
        "HELM_CACHE_HOME": str(cache_dir),
        "HELM_CONFIG_HOME": str(cfg_dir),
        "HELM_DATA_HOME": str(data_dir),
    })


def _clear_stuck_helm_release(
    helm_bin: str,
    release: str,
    namespace: str,
    kc_path: Path,
    env: Dict[str, str],
    logs: List[str],
) -> None:
    """Recover if a previous Helm operation left a release stuck in pending-* state."""
    st_proc = subprocess.run(
        [helm_bin, "status", release, "-n", namespace, "-o", "json", "--kubeconfig", str(kc_path)],
        capture_output=True,
        text=True,
        timeout=20,
        env=env,
        check=False,
    )
    if st_proc.returncode != 0:
        return
    try:
        st_json = json.loads(st_proc.stdout or "{}")
    except Exception:
        return
    rel_status = str((st_json.get("info") or {}).get("status") or "").lower()
    if rel_status == "pending-install":
        logs.append(f"[recovery] Release '{release}' was stuck in 'pending-install'; cleaning via helm uninstall before retrying.")
        un = subprocess.run(
            [helm_bin, "uninstall", release, "-n", namespace, "--kubeconfig", str(kc_path)],
            capture_output=True,
            text=True,
            timeout=45,
            env=env,
            check=False,
        )
        if un.stdout or un.stderr:
            logs.append((un.stdout or un.stderr).strip())
    elif rel_status in ("pending-upgrade", "pending-rollback"):
        logs.append(f"[recovery] Release '{release}' was stuck in '{rel_status}'; rolling back last healthy revision.")
        rb = subprocess.run(
            [helm_bin, "rollback", release, "0", "-n", namespace, "--kubeconfig", str(kc_path)],
            capture_output=True,
            text=True,
            timeout=45,
            env=env,
            check=False,
        )
        if rb.stdout or rb.stderr:
            logs.append((rb.stdout or rb.stderr).strip())


def _install_community_addon_sync(
    conn: Any,
    region: str,
    cluster_name: str,
    addon: AddonModel,
    cluster_info: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """Install or upgrade a Kubernetes community add-on via Helm CLI."""
    cfg = _COMMUNITY_ADDON_REPOS.get(addon.id)
    now_iso = _utcnow_naive().isoformat() + "Z"
    if not cfg or (not cfg.get("helm_repo_url") and not cfg.get("oci_chart")):
        return {
            "id": addon.id,
            "name": addon.name or addon.id,
            "status": "unsupported",
            "version": addon.version,
            "updatedAt": now_iso,
            "details": f'"{addon.id}" does not have an official Helm chart repository mapping.',
            "logs": f'Skipped "{addon.id}": no Helm chart repository configured.',
        }

    helm_bin = _resolve_helm_binary()
    if not helm_bin:
        return {
            "id": addon.id,
            "name": addon.name or cfg.get("release", addon.id),
            "status": "failed",
            "version": addon.version,
            "updatedAt": now_iso,
            "details": "Helm CLI is not installed on the backend host.",
            "logs": "Helm binary not found on PATH or /opt/homebrew/bin/helm.",
        }

    if not cluster_info:
        eks_client = _pooled_boto_client("eks", conn, region=region, config=AWS_FAST_CFG)
        cluster_info = eks_client.describe_cluster(name=cluster_name).get("cluster", {})

    endpoint = cluster_info.get("endpoint")
    ca_data = (cluster_info.get("certificateAuthority") or {}).get("data")
    if not endpoint or not ca_data:
        return {
            "id": addon.id,
            "name": addon.name or addon.id,
            "status": "failed",
            "version": addon.version,
            "updatedAt": now_iso,
            "details": f"Cluster '{cluster_name}' API endpoint is not ready yet.",
            "logs": "Cluster endpoint/certificateAuthority missing.",
        }

    release = str(cfg.get("release") or addon.id)
    namespace = str(cfg.get("namespace") or "kube-system")
    chart = str(cfg.get("chart") or addon.id)
    logs: List[str] = [f"[{now_iso}] Starting Helm install for {addon.name or release} (namespace={namespace})"]

    release_lock = _get_helm_lock(cluster_name, release)
    with release_lock:
        tmpdir = tempfile.mkdtemp(prefix="tesserak_helm_")
        try:
            tmp_path = Path(tmpdir)
            kc_path = tmp_path / "kubeconfig"
            kc_path.write_text(build_eks_kubeconfig_yaml(cluster_name, endpoint, ca_data, region))
            env = _isolated_helm_env(conn, kc_path, region, tmp_path)

            if cfg.get("oci_chart"):
                chart_ref = str(cfg["oci_chart"])
            else:
                repo_name = str(cfg["helm_repo_name"])
                repo_url = str(cfg["helm_repo_url"])
                logs.append(f"$ helm repo add {repo_name} {repo_url} --force-update")
                add_proc = subprocess.run(
                    [helm_bin, "repo", "add", repo_name, repo_url, "--force-update"],
                    capture_output=True,
                    text=True,
                    timeout=30,
                    env=env,
                    check=False,
                )
                if add_proc.stdout or add_proc.stderr:
                    logs.append((add_proc.stdout or add_proc.stderr).strip())
                if add_proc.returncode != 0:
                    return {
                        "id": addon.id,
                        "name": addon.name or release,
                        "releaseName": release,
                        "namespace": namespace,
                        "chart": chart,
                        "status": "failed",
                        "version": addon.version,
                        "updatedAt": now_iso,
                        "details": (add_proc.stderr or add_proc.stdout or "helm repo add failed").strip(),
                        "logs": "\n".join(logs),
                    }
                logs.append(f"$ helm repo update {repo_name}")
                upd_proc = subprocess.run(
                    [helm_bin, "repo", "update", repo_name],
                    capture_output=True,
                    text=True,
                    timeout=45,
                    env=env,
                    check=False,
                )
                if upd_proc.stdout or upd_proc.stderr:
                    logs.append((upd_proc.stdout or upd_proc.stderr).strip())
                chart_ref = f"{repo_name}/{chart}"

            _clear_stuck_helm_release(helm_bin, release, namespace, kc_path, env, logs)

            base_cmd = [
                helm_bin,
                "upgrade",
                "--install",
                release,
                chart_ref,
                "--kubeconfig",
                str(kc_path),
                "--namespace",
                namespace,
                "--create-namespace",
                "--history-max",
                "5",
                "--timeout",
                "5m",
            ]
            for s_arg in cfg.get("set_args", []):
                base_cmd.extend(["--set", s_arg])
            if cfg.get("needs_cluster_name"):
                flag = "settings.clusterName" if addon.id == "karpenter" else "clusterName"
                base_cmd.extend(["--set", f"{flag}={cluster_name}"])
            if cfg.get("needs_cluster_region"):
                base_cmd.extend([
                    "--set", f"autoDiscovery.clusterName={cluster_name}",
                    "--set", f"awsRegion={region}",
                ])
            if addon.valuesYaml and addon.valuesYaml.strip():
                val_file = tmp_path / "custom-values.yaml"
                val_file.write_text(addon.valuesYaml.strip() + "\n")
                base_cmd.extend(["--values", str(val_file)])
                logs.append("[custom values] Attached custom values.yaml overrides.")

            req_ver = (addon.version or "").strip().lstrip("v")
            cmd = list(base_cmd) + (["--version", req_ver] if req_ver else [])
            logs.append(f"$ helm upgrade --install {release} {chart_ref} -n {namespace}" + (f" --version {req_ver}" if req_ver else ""))
            proc = subprocess.run(cmd, capture_output=True, text=True, timeout=180, env=env, check=False)
            if proc.stdout:
                logs.append(proc.stdout.strip())
            if proc.stderr:
                logs.append(proc.stderr.strip())

            # Retry without pinned --version if GitHub release app tag didn't match Helm chart semver
            if proc.returncode != 0 and req_ver:
                err_l = (proc.stderr or proc.stdout or "").lower()
                if "not found" in err_l or "chart" in err_l:
                    logs.append("[fallback] Requested version not found in chart index; retrying with latest compatible chart version.")
                    proc = subprocess.run(base_cmd, capture_output=True, text=True, timeout=180, env=env, check=False)
                    if proc.stdout:
                        logs.append(proc.stdout.strip())
                    if proc.stderr:
                        logs.append(proc.stderr.strip())

            # Auto-recover if release raced into another-operation error
            if proc.returncode != 0 and "another operation" in (proc.stderr or proc.stdout or "").lower():
                _clear_stuck_helm_release(helm_bin, release, namespace, kc_path, env, logs)
                proc = subprocess.run(base_cmd, capture_output=True, text=True, timeout=180, env=env, check=False)
                if proc.stdout:
                    logs.append(proc.stdout.strip())
                if proc.stderr:
                    logs.append(proc.stderr.strip())

            if proc.returncode != 0:
                err_msg = (proc.stderr or proc.stdout or "Helm install failed").strip().splitlines()
                return {
                    "id": addon.id,
                    "name": addon.name or release,
                    "releaseName": release,
                    "namespace": namespace,
                    "chart": chart,
                    "status": "failed",
                    "version": addon.version,
                    "valuesYaml": addon.valuesYaml or "",
                    "updatedAt": _utcnow_naive().isoformat() + "Z",
                    "details": err_msg[-1] if err_msg else "Helm install failed",
                    "logs": "\n".join(logs),
                }

            notes_proc = subprocess.run(
                [helm_bin, "get", "notes", release, "-n", namespace, "--kubeconfig", str(kc_path)],
                capture_output=True,
                text=True,
                timeout=15,
                env=env,
                check=False,
            )
            notes_text = (notes_proc.stdout or "").strip() if notes_proc.returncode == 0 else ""

            return {
                "id": addon.id,
                "name": addon.name or release,
                "releaseName": release,
                "namespace": namespace,
                "chart": chart,
                "status": "installed",
                "version": addon.version or "latest",
                "valuesYaml": addon.valuesYaml or "",
                "updatedAt": _utcnow_naive().isoformat() + "Z",
                "notes": notes_text,
                "details": (proc.stdout or "Helm release installed").strip().splitlines()[0] if proc.stdout else "Installed",
                "logs": "\n".join(logs),
            }
        except subprocess.TimeoutExpired:
            logs.append("[error] Helm command timed out.")
            return {
                "id": addon.id,
                "name": addon.name or release,
                "releaseName": release,
                "namespace": namespace,
                "chart": chart,
                "status": "failed",
                "version": addon.version,
                "updatedAt": _utcnow_naive().isoformat() + "Z",
                "details": f"Timed out installing {release} via Helm.",
                "logs": "\n".join(logs),
            }
        except Exception as exc:
            logs.append(f"[error] {exc}")
            return {
                "id": addon.id,
                "name": addon.name or release,
                "releaseName": release,
                "namespace": namespace,
                "chart": chart,
                "status": "failed",
                "version": addon.version,
                "updatedAt": _utcnow_naive().isoformat() + "Z",
                "details": str(exc),
                "logs": "\n".join(logs),
            }
        finally:
            shutil.rmtree(tmpdir, ignore_errors=True)


async def install_community_addon(
    conn: Any,
    region: str,
    cluster_name: str,
    addon: AddonModel,
    cluster_info: Optional[Dict[str, Any]] = None,
) -> dict:
    """Install a community addon using Helm."""
    return await asyncio.to_thread(_install_community_addon_sync, conn, region, cluster_name, addon, cluster_info)

class VpcSelection(BaseModel):
    id: Optional[str] = ""
    isNew: bool = False
    cidr: Optional[str] = None


class EnvironmentConfigModel(BaseModel):
    type: Optional[str] = "Non-Prod"
    endpoint: str = "public-private"
    availabilityZones: List[str] = []
    kubernetesVersion: Optional[str] = None


class TagModel(BaseModel):
    key: str
    value: str


class VpcCreateRequest(BaseModel):
    name: str
    cidr: str = "10.0.0.0/16"
    region: str
    accountId: Optional[str] = None
    availabilityZones: List[str] = []


class ClusterRequest(BaseModel):
    name: str
    accountId: Optional[str] = None
    region: str
    vpc: Optional[VpcSelection] = None
    amiType: Optional[str] = "amazon-linux-2023/x86_64/standard"
    amiId: Optional[str] = None
    amiManual: bool = False
    createNodeGroup: bool = True
    capacityType: str = "ON_DEMAND"
    diskSize: int = 20
    publicSubnets: Optional[List[str]] = []
    privateSubnets: Optional[List[str]] = []
    # Which of the two bucket lists above the initial managed node group should launch into.
    # "auto" preserves the historical behaviour (all cluster subnets); explicit ids win over both.
    nodeGroupSubnetScope: Optional[str] = "auto"
    nodeGroupSubnets: Optional[List[str]] = []
    enableClusterLogs: bool = False
    authenticationMode: str = "API_AND_CONFIG_MAP"
    bootstrapClusterAdmin: bool = True
    deletionProtection: bool = False
    ipFamily: str = "ipv4"
    serviceIpv4Cidr: Optional[str] = None
    environment: Optional[EnvironmentConfigModel] = None
    tags: Optional[List[TagModel]] = []
    addons: Optional[List[AddonModel]] = []
    nodeGroupName: Optional[str] = None
    instanceType: str = "t3.medium"
    desiredNodes: int = 2
    minNodes: int = 1
    maxNodes: int = 3
    roleArn: Optional[str] = None


class NodeGroupCreateRequest(BaseModel):
    nodegroupName: str
    amiType: str = "amazon-linux-2023/x86_64/standard"
    amiId: Optional[str] = None
    amiManual: bool = False
    instanceTypes: List[str] = ["t3.medium"]
    capacityType: str = "ON_DEMAND"
    minSize: int = 1
    desiredSize: int = 2
    maxSize: int = 4
    diskSize: int = 20
    subnets: Optional[List[str]] = []
    nodeRoleArn: Optional[str] = None


class TaintModel(BaseModel):
    key: str
    value: str = ""
    effect: str


class NodeGroupUpdateRequest(BaseModel):
    """Desired end-state for a managed node group update.

    Every field is optional and unset means "leave alone", so one Save can carry a
    scaling change, a label change, or both. The server diffs against the live node
    group before calling EKS: UpdateNodegroupConfig takes labels/taints as deltas
    (addOrUpdate*/remove*), not replacements, so sending a full set every time would
    make removals impossible.
    """

    minSize: Optional[int] = None
    desiredSize: Optional[int] = None
    maxSize: Optional[int] = None
    labels: Optional[Dict[str, str]] = None
    taints: Optional[List[TaintModel]] = None
    tags: Optional[Dict[str, str]] = None
    maxUnavailable: Optional[int] = None
    maxUnavailablePercentage: Optional[int] = None
    updateStrategy: Optional[str] = None
    nodeRepairEnabled: Optional[bool] = None

class CommunityAddonInstallRequest(BaseModel):
    addonId: str
    name: Optional[str] = None
    version: Optional[str] = None
    valuesYaml: Optional[str] = None


class ClusterSupportResponse(BaseModel):
    """Where a cluster's Kubernetes version sits in its AWS support window.

    Optional on ``ClusterResponse`` with a default, so a payload cached before
    this field existed still deserialises. ``state`` is ``unknown`` whenever the
    version cannot be placed -- absent from the catalog, catalog degraded, or a
    version with no support dates -- which renders as an em dash rather than a
    claim the data does not support.
    """

    state: str = "unknown"
    version: Optional[str] = None
    endOfStandardSupport: Optional[str] = None
    endOfExtendedSupport: Optional[str] = None
    daysToStandardEnd: Optional[int] = None
    daysToExtendedEnd: Optional[int] = None


class ClusterResponse(BaseModel):
    name: str
    status: str
    accountId: str
    region: str
    version: str
    endpoint: Optional[str] = None
    stateStatus: str
    stateDifferences: List[str] = []
    createdAt: datetime
    deletedAt: Optional[datetime] = None
    deletedBy: Optional[str] = None  # 'aws-console' or 'tool'
    support: Optional[ClusterSupportResponse] = None

@app.get("/")
async def root():
    return {"message": "Tesserak | EKS Cluster Management API"}

def _create_vpc_sync(conn: Any, payload: VpcCreateRequest) -> Dict[str, Any]:
    ec2 = _pooled_boto_client(
        "ec2",
        conn,
        region=payload.region or conn.region or "us-east-1",
        config=AWS_FAST_CFG,
    )
    vpc_cidr = (payload.cidr or "10.0.0.0/16").strip()
    network = ipaddress.ip_network(vpc_cidr, strict=False)
    subnets_iter = list(network.subnets(new_prefix=min(24, network.prefixlen + 8)))
    if len(subnets_iter) < 2:
        subnets_iter = list(network.subnets(prefixlen_diff=1))

    vpc_resp = ec2.create_vpc(CidrBlock=str(network))
    vpc_id = vpc_resp["Vpc"]["VpcId"]
    ec2.modify_vpc_attribute(VpcId=vpc_id, EnableDnsSupport={"Value": True})
    ec2.modify_vpc_attribute(VpcId=vpc_id, EnableDnsHostnames={"Value": True})
    ec2.create_tags(Resources=[vpc_id], Tags=[{"Key": "Name", "Value": payload.name}])

    igw = ec2.create_internet_gateway()["InternetGateway"]["InternetGatewayId"]
    ec2.attach_internet_gateway(InternetGatewayId=igw, VpcId=vpc_id)
    rt = ec2.create_route_table(VpcId=vpc_id)["RouteTable"]["RouteTableId"]
    ec2.create_route(RouteTableId=rt, DestinationCidrBlock="0.0.0.0/0", GatewayId=igw)

    azs = [z for z in payload.availabilityZones if z]
    if len(azs) < 2:
        avail = [z["ZoneName"] for z in ec2.describe_availability_zones(Filters=[{"Name": "state", "Values": ["available"]}])["AvailabilityZones"]]
        for z in avail:
            if z not in azs:
                azs.append(z)
            if len(azs) >= 2:
                break

    created_subnets = []
    for idx, az in enumerate(azs[:3]):
        sub = ec2.create_subnet(
            VpcId=vpc_id,
            CidrBlock=str(subnets_iter[idx]),
            AvailabilityZone=az,
        )["Subnet"]["SubnetId"]
        ec2.modify_subnet_attribute(SubnetId=sub, MapPublicIpOnLaunch={"Value": True})
        ec2.associate_route_table(SubnetId=sub, RouteTableId=rt)
        ec2.create_tags(Resources=[sub], Tags=[{"Key": "Name", "Value": f"{payload.name}-{az}"}])
        created_subnets.append(sub)

    return {"vpcId": vpc_id, "subnetIds": created_subnets}


@app.post("/api/vpc", dependencies=[Depends(require_auth_if_configured)])
async def create_vpc(payload: VpcCreateRequest, request: Request):
    tenant = await resolve_tenant_context(request, allow_default_email=False)
    await _require_platform_scope(tenant, "clusters:write")
    conn = await _resolve_account_connection(tenant.user_email, payload.accountId, org_id=tenant.org_id)
    try:
        return await asyncio.to_thread(_create_vpc_sync, conn, payload)
    except Exception as e:
        raise HTTPException(status_code=400, detail=f"VPC creation failed: {str(e)}")


def _resolve_eks_role_arn(iam_client, explicit_role: Optional[str] = None) -> str:
    if explicit_role and explicit_role.strip():
        return explicit_role.strip()
    env_role = os.getenv("EKS_CLUSTER_ROLE_ARN", "").strip()
    if env_role:
        return env_role

    candidates = []
    for role in iam_client.list_roles(MaxItems=200).get("Roles", []):
        arn = role.get("Arn", "")
        if "/aws-service-role/" in arn:
            continue
        doc = json.dumps(role.get("AssumeRolePolicyDocument", {}))
        if "eks.amazonaws.com" in doc:
            candidates.append((role.get("RoleName", ""), arn))

    for preferred in ("eks-cluster-role", "amazoneksclusterrole", "amazoneksautoclusterrole"):
        for rname, rarn in candidates:
            if rname.lower() == preferred:
                return rarn
    for rname, rarn in candidates:
        if "cluster" in rname.lower():
            return rarn
    if candidates:
        return candidates[0][1]

    # Auto-provision standard EKS cluster role when none exists
    role_name = "TesserakEKSClusterRole"
    trust_policy = json.dumps({
        "Version": "2012-10-17",
        "Statement": [{
            "Effect": "Allow",
            "Principal": {"Service": "eks.amazonaws.com"},
            "Action": "sts:AssumeRole",
        }],
    })
    created = iam_client.create_role(
        RoleName=role_name,
        AssumeRolePolicyDocument=trust_policy,
        Description="EKS Cluster Service Role managed by Tesserak",
    )
    iam_client.attach_role_policy(
        RoleName=role_name,
        PolicyArn="arn:aws:iam::aws:policy/AmazonEKSClusterPolicy",
    )
    return created["Role"]["Arn"]


def _resolve_cluster_subnets(ec2_client, vpc_id: Optional[str], availability_zones: List[str]) -> List[str]:
    env_subnets = [s.strip() for s in os.getenv("SUBNET_IDS", "").split(",") if s.strip()]
    if not vpc_id and env_subnets:
        return env_subnets

    filters = [{"Name": "vpc-id", "Values": [vpc_id]}] if vpc_id else [{"Name": "default-for-az", "Values": ["true"]}]
    all_subnets = ec2_client.describe_subnets(Filters=filters).get("Subnets", [])
    if not all_subnets:
        raise ValueError(f"No subnets found for VPC '{vpc_id or 'default'}'. Choose a VPC with at least 2 subnets in different availability zones.")

    selected: List[str] = []
    seen_az: set[str] = set()
    preferred_azs = set(availability_zones or [])

    if preferred_azs:
        for sub in all_subnets:
            if sub["AvailabilityZone"] in preferred_azs and sub["AvailabilityZone"] not in seen_az:
                selected.append(sub["SubnetId"])
                seen_az.add(sub["AvailabilityZone"])
    for sub in all_subnets:
        if len(seen_az) >= 2 and selected:
            break
        if sub["AvailabilityZone"] not in seen_az:
            selected.append(sub["SubnetId"])
            seen_az.add(sub["AvailabilityZone"])

    if len(selected) < 2:
        for sub in all_subnets:
            if sub["SubnetId"] not in selected:
                selected.append(sub["SubnetId"])
            if len(selected) >= 2:
                break

    if len(seen_az) < 2:
        raise ValueError("AWS EKS requires subnets in at least 2 distinct Availability Zones.")
    return selected


NODE_GROUP_SUBNET_SCOPES = {"auto", "public", "private"}


def _resolve_nodegroup_subnets(
    scope: Optional[str],
    explicit: Optional[List[str]],
    public_subnets: Optional[List[str]],
    private_subnets: Optional[List[str]],
    cluster_subnets: List[str],
) -> List[str]:
    """Pick the subnets a managed node group should launch into.

    A node group must NOT silently inherit the cluster's whole public+private subnet
    union: EKS emits Ec2SubnetInvalidConfiguration (and then NodeCreationFailure ~15min
    later) for any subnet without MapPublicIpOnLaunch. Subnets are immutable on an
    existing node group, so a wrong choice here means delete-and-recreate.

    Precedence: explicit ids -> requested scope -> the cluster union ("auto").
    When the requested scope resolves to nothing we fall back to the union rather
    than raising: the wizard's new-VPC path has no subnets at all, and blocking there
    would reject every legitimate new-VPC cluster.
    """
    explicit_ids = [s.strip() for s in (explicit or []) if s and s.strip()]
    if explicit_ids:
        return list(dict.fromkeys(explicit_ids))

    normalized = (scope or "auto").strip().lower()
    if normalized not in NODE_GROUP_SUBNET_SCOPES:
        logger.warning("Unknown node group subnet scope %r; falling back to 'auto'", _sanitize_log_value(scope))
        normalized = "auto"

    scoped = public_subnets if normalized == "public" else private_subnets if normalized == "private" else []
    scoped_ids = [s.strip() for s in scoped if s and s.strip()]
    if scoped_ids:
        return list(dict.fromkeys(scoped_ids))

    if normalized != "auto":
        # The requested bucket is empty. Prefer the other one before falling back to the
        # cluster union, which may include subnets the caller never selected (when fewer than
        # two explicit subnets exist, _resolve_cluster_subnets picks from the whole VPC).
        other = private_subnets if normalized == "public" else public_subnets
        other_ids = [s.strip() for s in other if s and s.strip()]
        if other_ids:
            logger.warning(
                "Node group subnet scope '%s' resolved to no subnets; using the %s subnets instead",
                _sanitize_log_value(normalized),
                _sanitize_log_value("private" if normalized == "public" else "public"),
            )
            return list(dict.fromkeys(other_ids))
        logger.warning(
            "Node group subnet scope '%s' resolved to no subnets; using all cluster subnets",
            _sanitize_log_value(normalized),
        )
    return list(cluster_subnets)


def _error_code_of(exc: BaseException) -> str:
    """Best-effort AWS error code, so callers can branch on the fault without botocore's shape."""
    response = getattr(exc, "response", None)
    if isinstance(response, dict):
        return str((response.get("Error") or {}).get("Code") or "")
    return ""


def _assert_subnets_exist(ec2_client, subnet_ids: List[str], region: str) -> None:
    """Fail fast with a clear 400 when a caller names subnets that do not exist."""
    ids = [s for s in (subnet_ids or []) if s]
    if not ids:
        return
    try:
        found = ec2_client.describe_subnets(SubnetIds=ids).get("Subnets", [])
    except Exception as exc:  # noqa: BLE001 - surfaced to the caller as a validation error
        # EC2 raises InvalidSubnetID.NotFound rather than returning a partial list, so an
        # unknown id arrives here rather than reaching the `missing` computation below.
        if _error_code_of(exc) == "InvalidSubnetID.NotFound":
            raise HTTPException(
                status_code=400,
                detail=f"Node group subnet(s) not found in region {region}: {', '.join(ids)}",
            )
        raise HTTPException(status_code=400, detail=f"Unable to validate node group subnets in {region}: {exc}")
    known = {s.get("SubnetId") for s in found}
    missing = [s for s in ids if s not in known]
    if missing:
        raise HTTPException(
            status_code=400,
            detail=f"Node group subnet(s) not found in region {region}: {', '.join(missing)}",
        )


def _create_eks_cluster_sync(
    conn: Any,
    cluster: ClusterRequest,
    user_email: str,
    org_id: Optional[str] = None,
):
    region = cluster.region or conn.region or "us-east-1"
    sts_client = _pooled_boto_client("sts", conn, region=region, config=AWS_FAST_CFG)
    eks_client = _pooled_boto_client("eks", conn, region=region, config=AWS_FAST_CFG)
    ec2_client = _pooled_boto_client("ec2", conn, region=region, config=AWS_FAST_CFG)
    iam_client = _pooled_boto_client("iam", conn, region=region, config=AWS_FAST_CFG)

    account_id = cluster.accountId or sts_client.get_caller_identity()["Account"]

    env_cfg = cluster.environment
    k8s_version = (env_cfg.kubernetesVersion if env_cfg else None) or ""
    if not k8s_version:
        supported = _get_eks_supported_versions_sync(conn, region)
        k8s_version = supported.get("latest") or "1.33"

    endpoint_mode = (env_cfg.endpoint if env_cfg else "public-private").lower()
    if endpoint_mode == "public":
        pub_access, priv_access = True, False
    elif endpoint_mode == "private":
        pub_access, priv_access = False, True
    else:
        pub_access, priv_access = True, True

    vpc_id = cluster.vpc.id if cluster.vpc and cluster.vpc.id else None
    azs = env_cfg.availabilityZones if env_cfg else []
    explicit_subnets = list(dict.fromkeys([s for s in ([*(cluster.publicSubnets or []), *(cluster.privateSubnets or [])]) if s]))
    subnet_ids = explicit_subnets if len(explicit_subnets) >= 2 else _resolve_cluster_subnets(ec2_client, vpc_id, azs)
    explicit_cluster_role = (cluster.roleArn or "").strip() or (getattr(conn, "clusterRoleArn", None) or "").strip() or None
    role_arn = _resolve_eks_role_arn(iam_client, explicit_cluster_role)

    tags_dict = {
        t.key.strip(): t.value.strip()
        for t in (cluster.tags or [])
        if t.key and t.key.strip()
    }
    tags_dict.setdefault("ManagedBy", "Tesserak")
    if env_cfg and env_cfg.type:
        tags_dict.setdefault("Environment", env_cfg.type)

    create_payload = cluster.dict()
    create_payload["nodeGroupName"] = cluster.nodeGroupName or f"{cluster.name}-ng"
    initial_state = state_data.create_initial_state(create_payload, user_email)
    if org_id is not None:
        state_manager.save_cluster_state(user_email, cluster.name, initial_state, org_id=org_id)
    else:
        state_manager.save_cluster_state(user_email, cluster.name, initial_state)

    auth_mode = (cluster.authenticationMode or "API_AND_CONFIG_MAP").strip().upper()
    if auth_mode not in {"API", "API_AND_CONFIG_MAP", "CONFIG_MAP"}:
        auth_mode = "API_AND_CONFIG_MAP"

    ip_family = (cluster.ipFamily or "ipv4").strip().lower()
    if ip_family not in {"ipv4", "ipv6"}:
        ip_family = "ipv4"

    net_cfg: Dict[str, Any] = {"ipFamily": ip_family}
    if ip_family == "ipv4" and cluster.serviceIpv4Cidr and cluster.serviceIpv4Cidr.strip():
        net_cfg["serviceIpv4Cidr"] = cluster.serviceIpv4Cidr.strip()

    create_kwargs: Dict[str, Any] = {
        "name": cluster.name,
        "version": k8s_version,
        "roleArn": role_arn,
        "resourcesVpcConfig": {
            "subnetIds": subnet_ids,
            "endpointPublicAccess": pub_access,
            "endpointPrivateAccess": priv_access,
        },
        "accessConfig": {
            "bootstrapClusterCreatorAdminPermissions": bool(cluster.bootstrapClusterAdmin),
            "authenticationMode": auth_mode,
        },
        "kubernetesNetworkConfig": net_cfg,
        "deletionProtection": bool(cluster.deletionProtection),
        "tags": tags_dict,
    }
    if cluster.enableClusterLogs:
        create_kwargs["logging"] = {
            "clusterLogging": [
                {
                    "types": ["api", "audit", "authenticator", "controllerManager", "scheduler"],
                    "enabled": True,
                }
            ]
        }

    response = eks_client.create_cluster(**create_kwargs)
    aws_cluster = response["cluster"]
    aws_details = {
        "status": aws_cluster["status"],
        "version": aws_cluster["version"],
        "endpoint": aws_cluster.get("endpoint"),
        "region": region,
        "aws_response": aws_cluster,
    }
    updated_state = state_data.record_state_change(initial_state, "create", aws_details)
    if org_id is not None:
        state_manager.save_cluster_state(user_email, cluster.name, updated_state, org_id=org_id)
    else:
        state_manager.save_cluster_state(user_email, cluster.name, updated_state)
    return account_id, region, aws_cluster


async def _finalize_cluster_addons(
    conn: Any,
    region: str,
    cluster_name: str,
    addons: List[AddonModel],
    eks_version: str,
    nodegroup_req: Optional[NodeGroupCreateRequest] = None,
    user_email: str = "",
    org_id: Optional[str] = None,
) -> None:
    if not addons and not nodegroup_req:
        return
    try:
        eks_client = _pooled_boto_client("eks", conn, region=region, config=AWS_FAST_CFG)
        await asyncio.to_thread(
            lambda: eks_client.get_waiter("cluster_active").wait(
                name=cluster_name,
                WaiterConfig={"Delay": 30, "MaxAttempts": 40},
            )
        )
        cluster_info = await asyncio.to_thread(
            lambda: eks_client.describe_cluster(name=cluster_name)["cluster"]
        )
        if nodegroup_req:
            try:
                await asyncio.to_thread(
                    _create_nodegroup_sync,
                    conn,
                    cluster_name,
                    nodegroup_req,
                    user_email,
                    region,
                    org_id,
                )
                has_community = any(a.type != "aws" for a in addons)
                if has_community:
                    try:
                        await asyncio.to_thread(
                            lambda: eks_client.get_waiter("nodegroup_active").wait(
                                clusterName=cluster_name,
                                nodegroupName=nodegroup_req.nodegroupName,
                                WaiterConfig={"Delay": 20, "MaxAttempts": 30},
                            )
                        )
                    except Exception as wait_exc:
                        logger.warning(
                            "Nodegroup waiter ended early for %s: %s",
                            _sanitize_log_value(cluster_name),
                            _sanitize_log_value(wait_exc),
                        )
            except Exception as ng_exc:
                logger.warning(
                    "Initial nodegroup creation skipped/failed for %s: %s",
                    _sanitize_log_value(cluster_name),
                    _sanitize_log_value(ng_exc),
                )

        community_results: List[Dict[str, Any]] = []
        oidc_issuer = (((cluster_info.get("identity") or {}).get("oidc")) or {}).get("issuer") or ""
        needs_irsa = any(a.type == "aws" and a.id in _ADDON_IRSA_PROFILES for a in addons)
        iam_client = None
        if needs_irsa:
            try:
                iam_client = _pooled_boto_client("iam", conn, region=region, config=AWS_FAST_CFG)
            except Exception as exc:
                logger.warning(
                    "Could not build an IAM client for add-on IRSA on %s: %s",
                    _sanitize_log_value(cluster_name),
                    _sanitize_log_value(exc),
                )
        for addon in addons:
            if addon.type == "aws":
                await install_aws_addon(
                    eks_client,
                    cluster_name,
                    addon,
                    eks_version,
                    iam_client=iam_client,
                    oidc_issuer=oidc_issuer,
                    cluster_arn=cluster_info.get("arn") or "",
                )
            else:
                res = await install_community_addon(conn, region, cluster_name, addon, cluster_info)
                community_results.append(res)

        if user_email:
            try:
                ng_names = await asyncio.to_thread(
                    lambda: eks_client.list_nodegroups(clusterName=cluster_name).get("nodegroups", [])
                )
                live_ngs = await asyncio.to_thread(
                    lambda: [eks_client.describe_nodegroup(clusterName=cluster_name, nodegroupName=n)["nodegroup"] for n in ng_names[:20]]
                )
                curr = (
                    state_manager.get_cluster_state(user_email, cluster_name, org_id=org_id)
                    if org_id is not None
                    else state_manager.get_cluster_state(user_email, cluster_name)
                )
                base_state = dict(curr.get("state", curr)) if curr else {"name": cluster_name, "region": region}
                updated = state_data.record_state_change(
                    base_state,
                    "finalize_addons",
                    {
                        "status": cluster_info.get("status", "ACTIVE"),
                        "version": cluster_info.get("version", eks_version),
                        "endpoint": cluster_info.get("endpoint"),
                        "nodeGroups": live_ngs,
                        "communityAddons": community_results,
                    },
                )
                if org_id is not None:
                    state_manager.save_cluster_state(user_email, cluster_name, updated, org_id=org_id)
                else:
                    state_manager.save_cluster_state(user_email, cluster_name, updated)
                invalidate_cluster_list_cache(user_email, org_id=org_id)
            except Exception as sync_exc:
                logger.warning(
                    "Post-finalize local state sync skipped for %s: %s",
                    _sanitize_log_value(cluster_name),
                    _sanitize_log_value(sync_exc),
                )
    except Exception as exc:
        logger.warning(
            "Background addon/nodegroup finalization skipped/failed for %s: %s",
            _sanitize_log_value(cluster_name),
            _sanitize_log_value(exc),
        )


@app.post("/clusters", response_model=ClusterResponse, dependencies=[Depends(require_auth_if_configured)])
async def create_cluster(cluster: ClusterRequest, request: Request):
    try:
        tenant = await resolve_tenant_context(request, allow_default_email=False)
        await _require_platform_scope(tenant, "clusters:write")
        conn = await _resolve_account_connection(tenant.user_email, cluster.accountId, org_id=tenant.org_id)
        pre_region = cluster.region or conn.region or "us-east-1"

        # Validate caller-supplied subnet ids BEFORE the cluster exists: a bad id here would
        # otherwise surface as a 400 after eks.create_cluster already succeeded, orphaning a
        # provisioned cluster with no node group and no add-ons.
        await asyncio.to_thread(
            _assert_subnets_exist,
            _pooled_boto_client("ec2", conn, region=pre_region, config=AWS_FAST_CFG),
            [
                *(cluster.nodeGroupSubnets or []),
                *(cluster.publicSubnets or []),
                *(cluster.privateSubnets or []),
            ],
            pre_region,
        )

        account_id, region, aws_cluster = await asyncio.to_thread(
            _create_eks_cluster_sync,
            conn,
            cluster,
            tenant.user_email,
            tenant.org_id,
        )
        invalidate_cluster_list_cache(tenant.user_email, org_id=tenant.org_id)

        initial_ng_req = None
        if cluster.createNodeGroup:
            # The created cluster's own subnets are authoritative for the "auto" fallback.
            cluster_subnets = (aws_cluster.get("resourcesVpcConfig", {}) or {}).get("subnetIds") or []
            ng_subnets = _resolve_nodegroup_subnets(
                cluster.nodeGroupSubnetScope,
                cluster.nodeGroupSubnets,
                cluster.publicSubnets,
                cluster.privateSubnets,
                cluster_subnets,
            )
            initial_ng_req = NodeGroupCreateRequest(
                nodegroupName=cluster.nodeGroupName or f"{cluster.name}-ng",
                amiType=cluster.amiType or "amazon-linux-2023/x86_64/standard",
                amiId=cluster.amiId,
                amiManual=bool(cluster.amiManual),
                instanceTypes=[cluster.instanceType or "t3.medium"],
                capacityType=(cluster.capacityType or "ON_DEMAND").upper(),
                minSize=max(0, int(cluster.minNodes)),
                desiredSize=max(1, int(cluster.desiredNodes)),
                maxSize=max(1, int(cluster.maxNodes)),
                diskSize=max(20, int(cluster.diskSize)),
                subnets=ng_subnets,
            )

        if cluster.addons or initial_ng_req:
            _track_background_task(
                _finalize_cluster_addons(
                    conn,
                    region,
                    cluster.name,
                    cluster.addons or [],
                    aws_cluster.get("version", "1.37"),
                    nodegroup_req=initial_ng_req,
                    user_email=tenant.user_email,
                    org_id=tenant.org_id,
                )
            )

        return ClusterResponse(
            name=aws_cluster["name"],
            status=aws_cluster["status"],
            accountId=account_id,
            region=region,
            version=aws_cluster.get("version", "1.33"),
            endpoint=aws_cluster.get("endpoint"),
            stateStatus="synced",
            createdAt=_utcnow_naive(),
        )
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=400, detail=str(e))

DELETED_CLUSTER_RETENTION_DAYS = 7


def _parse_utc_naive(val: Any) -> Optional[datetime]:
    """Normalize an ISO string or datetime object into a naive UTC datetime."""
    if not val:
        return None
    try:
        if isinstance(val, datetime):
            dt = val
        elif isinstance(val, str):
            dt = datetime.fromisoformat(val.replace("Z", "+00:00"))
        else:
            return None
        if dt.tzinfo is not None:
            dt = dt.astimezone(timezone.utc).replace(tzinfo=None)
        return dt
    except Exception:
        return None


def _coerce_utc_naive(value: Any) -> Optional[datetime]:
    """Normalise an AWS timestamp to a naive UTC datetime, or return None.

    Accepts the forms AWS actually returns across its APIs: a tz-aware or naive
    `datetime` (what botocore hands back for EKS `createdAt`), an ISO-8601 string,
    and an epoch number, which some other EKS timestamps use. Returns naive UTC so
    it compares against `_utcnow_naive()` without raising on the mix.

    Written because `float()` was being called on a datetime: it raises TypeError,
    the surrounding except swallowed it, and a rollback-window check was silently
    skipped rather than reported as unparseable.
    """
    if value is None or value == "":
        return None
    if isinstance(value, datetime):
        parsed = value
    elif isinstance(value, (int, float)):
        try:
            parsed = datetime.fromtimestamp(float(value), tz=timezone.utc)
        except (OverflowError, OSError, ValueError):
            return None
    else:
        text = str(value).strip()
        # `fromisoformat` rejects the trailing Z before 3.11 and microseconds of
        # unusual length, so normalise the two shapes AWS emits.
        if text.endswith("Z"):
            text = text[:-1] + "+00:00"
        try:
            parsed = datetime.fromisoformat(text)
        except ValueError:
            logger.warning(f"unrecognised AWS timestamp, cannot anchor a window on it: {value!r}")
            return None
    if parsed.tzinfo is not None:
        parsed = parsed.astimezone(timezone.utc).replace(tzinfo=None)
    return parsed


def _classify_support(
    cluster_version: Optional[str],
    support_catalog: Any,
) -> Optional[ClusterSupportResponse]:
    """Classify one Kubernetes version against a support catalog.

    Shared by the cluster list and the single-cluster support read, so the two
    surfaces cannot disagree about what a version means.

    Never raises: a support lookup problem must not take down the surface that
    shows it. Every failure degrades to `None`, which the caller renders as an
    em dash rather than a claim the data does not support.
    """
    if not cluster_version or support_catalog is None:
        return None
    try:
        classified = eks_support.classify_version(cluster_version, support_catalog)
    except Exception as exc:
        logger.warning(f"cluster support classification failed for {cluster_version}: {exc}")
        return None
    return ClusterSupportResponse(
        state=classified.get("state") or eks_support.STATE_UNKNOWN,
        version=classified.get("version"),
        endOfStandardSupport=classified.get("endOfStandardSupport"),
        endOfExtendedSupport=classified.get("endOfExtendedSupport"),
        daysToStandardEnd=classified.get("daysToStandardEnd"),
        daysToExtendedEnd=classified.get("daysToExtendedEnd"),
    )


def _list_clusters_sync(
    connection: Any,
    x_user_email: str,
    account_id: Optional[str] = None,
    org_id: Optional[str] = None,
) -> List[ClusterResponse]:
    region = connection.region or "us-east-1"
    eks_client = _pooled_boto_client("eks", connection, region=region, config=AWS_FAST_CFG)
    if not account_id:
        sts_client = _pooled_boto_client("sts", connection, region=region, config=AWS_FAST_CFG)
        account_id = sts_client.get_caller_identity()["Account"]

    response = eks_client.list_clusters()
    local_cluster_names = (
        state_manager.list_user_clusters(x_user_email, org_id=org_id)
        if org_id is not None
        else state_manager.list_user_clusters(x_user_email)
    )
    aws_cluster_names = response.get("clusters", [])
    all_cluster_names = sorted(set(local_cluster_names) | set(aws_cluster_names))
    if not all_cluster_names:
        return []

    current_time = _utcnow_naive()

    # One catalog fetch for the whole list, not one per cluster. The fetcher caches
    # per region for 300s, but six threads racing a cold cache would each pay for a
    # full paginated DescribeClusterVersions. `include_all=True` because the cluster
    # most in need of a support warning is the one on a version AWS has stopped
    # supporting, and those rows are absent from the default response.
    support_catalog: Any = None
    try:
        support_catalog = _get_eks_supported_versions_sync(connection, region, include_all=True)
    except Exception as exc:
        logger.warning(f"cluster support catalog unavailable, support column will read unknown: {exc}")

    def _support_for(cluster_version: Optional[str]) -> Optional[ClusterSupportResponse]:
        """Classify one version. Never raises: a support lookup problem must not
        take the whole cluster list down, so every failure degrades to `None`."""
        return _classify_support(cluster_version, support_catalog)

    def _describe_one(cname: str) -> Optional[ClusterResponse]:
        cstate = (
            state_manager.get_cluster_state(x_user_email, cname, org_id=org_id)
            if org_id is not None
            else state_manager.get_cluster_state(x_user_email, cname)
        )
        if cstate:
            state = dict(cstate.get("state", cstate))
            if "name" not in state:
                state["name"] = cname
        else:
            state = {"name": cname, "_aws_only": True}

        if state.get("deletedAt") and cname not in aws_cluster_names:
            deleted_at = _parse_utc_naive(state["deletedAt"])
            if deleted_at and (current_time - deleted_at) >= timedelta(days=DELETED_CLUSTER_RETENTION_DAYS):
                try:
                    if org_id is not None:
                        state_manager.delete_cluster_state(x_user_email, cname, org_id=org_id)
                    else:
                        state_manager.delete_cluster_state(x_user_email, cname)
                except Exception:
                    pass
                return None

        local_eks = _pooled_boto_client("eks", connection, region=region, config=AWS_FAST_CFG)
        try:
            cluster_info = local_eks.describe_cluster(name=cname)["cluster"]
            try:
                ng_names = local_eks.list_nodegroups(clusterName=cname).get("nodegroups", [])
            except Exception:
                ng_names = []
            aws_state = {
                "status": cluster_info["status"],
                "endpoint": cluster_info.get("endpoint"),
                "version": cluster_info.get("version"),
                "nodeGroups": [{"nodegroupName": n} for n in ng_names],
                "aws_response": cluster_info,
            }
            differences: List[str] = []
            if state.get("_aws_only"):
                state_status = "missing_local"
                differences = ["Cluster exists on AWS EKS; click Sync to import into local state"]
            else:
                try:
                    comparison = (
                        state_manager.compare_with_aws_state(x_user_email, cname, aws_state, org_id=org_id)
                        if org_id is not None
                        else state_manager.compare_with_aws_state(x_user_email, cname, aws_state)
                    )
                    state_status = comparison["status"]
                    differences = comparison.get("differences", [])
                    if state_status == "in_sync":
                        state_status = "synced"
                except Exception:
                    state_status = "unknown"

            created_at_val = (
                _parse_utc_naive(state.get("createdAt"))
                or _parse_utc_naive(cluster_info.get("createdAt"))
                or current_time
            )

            return ClusterResponse(
                name=cluster_info["name"],
                status=cluster_info["status"],
                accountId=account_id,
                region=cluster_info["arn"].split(":")[3],
                version=cluster_info["version"],
                endpoint=cluster_info.get("endpoint"),
                stateStatus=state_status,
                stateDifferences=differences,
                createdAt=created_at_val,
                deletedAt=None,
                deletedBy=None,
                support=_support_for(cluster_info.get("version")),
            )
        except local_eks.exceptions.ResourceNotFoundException:
            deleted_at = _parse_utc_naive(state.get("deletedAt"))
            if not deleted_at:
                deleted_at = current_time
                state["deletedAt"] = current_time.isoformat()
                state["deletedBy"] = (
                    state.get("deletedBy")
                    or state.get("deleteInitiatedBy")
                    or "aws-console"
                )
                if org_id is not None:
                    state_manager.save_cluster_state(x_user_email, cname, state, org_id=org_id)
                else:
                    state_manager.save_cluster_state(x_user_email, cname, state)
            elif (current_time - deleted_at) >= timedelta(days=DELETED_CLUSTER_RETENTION_DAYS):
                try:
                    if org_id is not None:
                        state_manager.delete_cluster_state(x_user_email, cname, org_id=org_id)
                    else:
                        state_manager.delete_cluster_state(x_user_email, cname)
                except Exception:
                    pass
                return None
            return ClusterResponse(
                name=cname,
                status="NOT_AVAILABLE",
                accountId=account_id,
                region=state.get("region", "unknown"),
                version=state.get("version", "unknown"),
                endpoint=None,
                stateStatus="deleted",
                createdAt=_parse_utc_naive(state.get("createdAt")) or current_time,
                deletedAt=deleted_at,
                deletedBy=state.get("deletedBy"),
                # No support state for a deleted cluster. The version here can be
                # the literal "unknown" placeholder, and a support period computed
                # for a cluster that no longer exists is noise either way.
                support=None,
            )

    results: List[ClusterResponse] = []
    with ThreadPoolExecutor(max_workers=min(6, len(all_cluster_names))) as pool:
        for item in pool.map(_describe_one, all_cluster_names):
            if item is not None:
                results.append(item)
    return results


@app.get("/clusters", response_model=List[ClusterResponse], dependencies=[Depends(require_auth_if_configured)])
async def list_clusters(
    request: Request,
    refresh: bool = False,
    account_id: Optional[str] = None,
):
    try:
        tenant = await resolve_tenant_context(request, allow_default_email=False)
        await _require_platform_scope(tenant, "clusters:read")
        cache_key = f"{tenant.org_id}::{(account_id or 'default').strip()}"
        db_cache_key = f"eks_clusters::{cache_key}"
        if not refresh:
            cached = _CLUSTER_LIST_CACHE.get(cache_key)
            if cached and cached[0] > time.monotonic():
                return cached[1]
            try:
                with get_db().session_scope() as session:
                    db_row = session.get(MetadataCacheRecord, db_cache_key)
                    if db_row and isinstance(db_row.payload_json, dict):
                        ts = float(db_row.payload_json.get("_ts") or 0)
                        items = db_row.payload_json.get("clusters")
                        if isinstance(items, list) and (time.time() - ts) < 300.0:
                            _CLUSTER_LIST_CACHE[cache_key] = (time.monotonic() + 60.0, items)
                            return items
            except Exception:
                pass

        connection = await _resolve_account_connection(tenant.user_email, account_id, org_id=tenant.org_id)

        _, _, resolved_account_id = await connection_manager.test_connection(connection, use_cache=not refresh)
        clusters = await asyncio.to_thread(
            _list_clusters_sync,
            connection,
            tenant.user_email,
            resolved_account_id,
            tenant.org_id,
        )
        _CLUSTER_LIST_CACHE[cache_key] = (time.monotonic() + 60.0, clusters)
        try:
            serialized = [c.model_dump() if hasattr(c, "model_dump") else dict(c) for c in clusters]
            with get_db().session_scope() as session:
                db_row = session.get(MetadataCacheRecord, db_cache_key)
                payload = {"_ts": time.time(), "clusters": serialized}
                now_iso = datetime.now(timezone.utc).isoformat()
                if db_row:
                    db_row.payload_json = payload
                    db_row.updated_at = now_iso
                else:
                    session.add(MetadataCacheRecord(cache_key=db_cache_key, payload_json=payload, updated_at=now_iso))
        except Exception:
            pass
        return clusters
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))

_MEM_UNITS = {
    "Ki": 1024,
    "Mi": 1024 ** 2,
    "Gi": 1024 ** 3,
    "Ti": 1024 ** 4,
    "Pi": 1024 ** 5,
    "Ei": 1024 ** 6,
    "K": 1000,
    "k": 1000,
    "M": 1000 ** 2,
    "G": 1000 ** 3,
    "T": 1000 ** 4,
    "P": 1000 ** 5,
    "E": 1000 ** 6,
}


def _parse_k8s_cpu_millicores(raw: Any) -> float:
    if raw is None:
        return 0.0
    s = str(raw).strip()
    if not s:
        return 0.0
    try:
        if s.endswith("m"):
            return float(s[:-1])
        if s.endswith("n"):
            return float(s[:-1]) / 1_000_000.0
        return float(s) * 1000.0
    except ValueError:
        return 0.0


def _parse_k8s_memory_bytes(raw: Any) -> int:
    if raw is None:
        return 0
    s = str(raw).strip()
    if not s:
        return 0
    for suffix, mult in _MEM_UNITS.items():
        if s.endswith(suffix):
            try:
                return int(float(s[: -len(suffix)]) * mult)
            except ValueError:
                return 0
    try:
        return int(float(s))
    except ValueError:
        return 0


def _derive_pod_display_status(pod: Dict[str, Any]) -> str:
    meta = pod.get("metadata", {}) or {}
    if meta.get("deletionTimestamp"):
        return "Terminating"
    status = pod.get("status", {}) or {}
    for cs in (status.get("initContainerStatuses") or []) + (status.get("containerStatuses") or []):
        waiting = (cs.get("state") or {}).get("waiting") or {}
        if waiting.get("reason"):
            return str(waiting["reason"])
        terminated = (cs.get("state") or {}).get("terminated") or {}
        if terminated.get("reason") and terminated.get("exitCode", 0) != 0:
            return str(terminated["reason"])
    return str(status.get("phase") or "Unknown")


def _parse_container_state(raw_state: Optional[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
    if not raw_state:
        return None
    if "running" in raw_state:
        r = raw_state["running"] or {}
        return {"status": "Running", "startedAt": r.get("startedAt")}
    if "waiting" in raw_state:
        w = raw_state["waiting"] or {}
        return {"status": "Waiting", "reason": w.get("reason"), "message": w.get("message")}
    if "terminated" in raw_state:
        t = raw_state["terminated"] or {}
        return {
            "status": "Terminated",
            "reason": t.get("reason"),
            "message": t.get("message"),
            "exitCode": t.get("exitCode"),
            "startedAt": t.get("startedAt"),
            "finishedAt": t.get("finishedAt"),
        }
    return None


def _build_container_details(
    specs: List[Dict[str, Any]],
    statuses: List[Dict[str, Any]],
    *,
    is_init: bool = False,
) -> List[Dict[str, Any]]:
    status_by_name = {s.get("name"): s for s in (statuses or []) if s.get("name")}
    out: List[Dict[str, Any]] = []
    for c in specs or []:
        cname = c.get("name") or ""
        cs = status_by_name.get(cname, {})
        res = c.get("resources") or {}
        out.append({
            "name": cname,
            "isInit": is_init,
            "image": cs.get("image") or c.get("image"),
            "imagePullPolicy": c.get("imagePullPolicy"),
            "imageId": cs.get("imageID"),
            "containerId": cs.get("containerID"),
            "ready": bool(cs.get("ready", False)),
            "started": bool(cs.get("started", False)),
            "restartCount": int(cs.get("restartCount") or 0),
            "state": _parse_container_state(cs.get("state")),
            "lastState": _parse_container_state(cs.get("lastState")),
            "ports": c.get("ports") or [],
            "requests": res.get("requests") or {},
            "limits": res.get("limits") or {},
            "volumeMounts": c.get("volumeMounts") or [],
            "envNames": [e.get("name") for e in (c.get("env") or []) if e.get("name")],
            "command": c.get("command") or [],
            "args": c.get("args") or [],
        })
    return out


def _extract_pod_summary(pod: Dict[str, Any]) -> Dict[str, Any]:
    meta = pod.get("metadata", {}) or {}
    spec = pod.get("spec", {}) or {}
    status = pod.get("status", {}) or {}
    c_statuses = status.get("containerStatuses") or []
    init_statuses = status.get("initContainerStatuses") or []
    total_containers = len(spec.get("containers") or [])
    ready_containers = sum(1 for c in c_statuses if c.get("ready"))
    restarts = sum(int(c.get("restartCount") or 0) for c in c_statuses)

    conditions = status.get("conditions") or []
    ready_cond = next((cond for cond in conditions if cond.get("type") == "Ready"), None)
    last_transition = (ready_cond or {}).get("lastTransitionTime") or max(
        (str(cond.get("lastTransitionTime") or "") for cond in conditions),
        default="",
    ) or None

    controlled_by = [
        {"kind": ref.get("kind"), "name": ref.get("name"), "uid": ref.get("uid")}
        for ref in (meta.get("ownerReferences") or [])
        if ref.get("kind") or ref.get("name")
    ]
    volumes = [
        {
            "name": v.get("name"),
            "source": next((k for k in v.keys() if k != "name"), "volume"),
        }
        for v in (spec.get("volumes") or [])
    ]

    raw_meta = {k: v for k, v in meta.items() if k != "managedFields"}
    raw_clean = {"kind": pod.get("kind") or "Pod", "apiVersion": pod.get("apiVersion") or "v1", "metadata": raw_meta, "spec": spec, "status": status}

    return {
        "name": meta.get("name") or "",
        "namespace": meta.get("namespace") or "default",
        "uid": meta.get("uid"),
        "status": _derive_pod_display_status(pod),
        "phase": status.get("phase") or "Unknown",
        "ready": f"{ready_containers}/{total_containers}" if total_containers else "0/0",
        "restarts": restarts,
        "podIp": status.get("podIP"),
        "hostIp": status.get("hostIP"),
        "nodeName": spec.get("nodeName"),
        "createdAt": meta.get("creationTimestamp"),
        "lastTransitionTime": last_transition,
        "controlledBy": controlled_by,
        "qosClass": status.get("qosClass"),
        "serviceAccountName": spec.get("serviceAccountName") or spec.get("serviceAccount"),
        "restartPolicy": spec.get("restartPolicy"),
        "terminationGracePeriodSeconds": spec.get("terminationGracePeriodSeconds"),
        "labels": meta.get("labels") or {},
        "annotations": meta.get("annotations") or {},
        "conditions": conditions,
        "volumes": volumes,
        "containers": _build_container_details(spec.get("containers") or [], c_statuses, is_init=False),
        "initContainers": _build_container_details(spec.get("initContainers") or [], init_statuses, is_init=True),
        "raw": raw_clean,
    }


def _fetch_k8s_runtime_sync(
    conn: Any,
    cluster_name: str,
    cluster_info: Dict[str, Any],
    region: str,
) -> tuple[Dict[str, Dict[str, Any]], List[Dict[str, Any]], Optional[str]]:
    """Query live Kubernetes Nodes and Pods via scoped EKS IAM kubeconfig."""
    if cluster_info.get("status") != "ACTIVE":
        return {}, [], None
    endpoint = cluster_info.get("endpoint")
    ca_data = (cluster_info.get("certificateAuthority") or {}).get("data")
    if not endpoint or not ca_data:
        return {}, [], None

    tmpdir = tempfile.mkdtemp(prefix="tesserak_k8s_")
    try:
        kc_path = Path(tmpdir) / "kubeconfig"
        kc_path.write_text(build_eks_kubeconfig_yaml(cluster_name, endpoint, ca_data, region))
        env = _pip_cli_env(build_eks_cli_env(conn, kc_path, region))
        proc = subprocess.run(
            ["kubectl", "--kubeconfig", str(kc_path), "get", "nodes,pods", "-A", "-o", "json"],
            capture_output=True,
            text=True,
            timeout=15,
            env=env,
            check=False,
        )
        if proc.returncode != 0:
            err = (proc.stderr or proc.stdout or "").strip().splitlines()
            msg = err[-1] if err else "Unable to query Kubernetes API"
            return {}, [], msg
        data = json.loads(proc.stdout or "{}")
        nodes_by_key: Dict[str, Dict[str, Any]] = {}
        pods: List[Dict[str, Any]] = []
        for item in data.get("items") or []:
            kind = item.get("kind")
            if kind == "Node":
                kname = (item.get("metadata") or {}).get("name")
                if kname:
                    nodes_by_key[kname] = item
            elif kind == "Pod":
                pods.append(_extract_pod_summary(item))
        pods.sort(key=lambda p: str(p.get("createdAt") or ""), reverse=True)
        return nodes_by_key, pods, None
    except FileNotFoundError:
        return {}, [], "kubectl CLI not installed on backend host"
    except subprocess.TimeoutExpired:
        return {}, [], "Timed out querying Kubernetes API for nodes and pods"
    except Exception as exc:
        return {}, [], f"Kubernetes API query skipped: {exc}"
    finally:
        shutil.rmtree(tmpdir, ignore_errors=True)


def _merge_nodes_and_compute_allocations(
    ec2_nodes: List[Dict[str, Any]],
    k8s_nodes_map: Dict[str, Dict[str, Any]],
    pods: List[Dict[str, Any]],
) -> List[Dict[str, Any]]:
    """Combine AWS EC2 instance data with Kubernetes node status, capacity allocation, conditions, labels & raw JSON."""
    pods_by_node: Dict[str, List[Dict[str, Any]]] = {}
    for p in pods:
        nname = p.get("nodeName")
        if nname:
            pods_by_node.setdefault(nname, []).append(p)

    # Index Kubernetes nodes by EC2 instanceId and private IP for exact matching
    k8s_by_instance: Dict[str, Dict[str, Any]] = {}
    k8s_by_ip: Dict[str, Dict[str, Any]] = {}
    matched_k8s_names: set[str] = set()
    for kname, knode in k8s_nodes_map.items():
        prov_id = str((knode.get("spec") or {}).get("providerID") or "")
        if "/" in prov_id:
            inst_id = prov_id.rsplit("/", 1)[-1]
            if inst_id.startswith("i-"):
                k8s_by_instance[inst_id] = knode
        for addr in (knode.get("status") or {}).get("addresses") or []:
            if addr.get("type") == "InternalIP" and addr.get("address"):
                k8s_by_ip[str(addr["address"])] = knode

    def _enrich_one(ec2_item: Dict[str, Any], knode: Optional[Dict[str, Any]]) -> Dict[str, Any]:
        node = dict(ec2_item)
        if not knode:
            return node
        meta = dict(knode.get("metadata") or {})
        meta.pop("managedFields", None)
        spec = knode.get("spec") or {}
        status = knode.get("status") or {}
        node_info = status.get("nodeInfo") or {}
        conditions = status.get("conditions") or []
        ready_cond = next((c for c in conditions if c.get("type") == "Ready"), {})
        kname = meta.get("name") or ""
        if kname:
            matched_k8s_names.add(kname)

        cap = status.get("capacity") or {}
        alloc = status.get("allocatable") or {}
        node_pods = pods_by_node.get(kname, [])
        active_node_pods = [p for p in node_pods if p.get("phase") not in ("Succeeded", "Failed")]

        req_cpu_mc = 0.0
        req_mem_bytes = 0
        for p in active_node_pods:
            for c in p.get("containers") or []:
                reqs = c.get("requests") or {}
                req_cpu_mc += _parse_k8s_cpu_millicores(reqs.get("cpu"))
                req_mem_bytes += _parse_k8s_memory_bytes(reqs.get("memory"))

        cap_cpu_mc = _parse_k8s_cpu_millicores(cap.get("cpu"))
        alloc_cpu_mc = _parse_k8s_cpu_millicores(alloc.get("cpu"))
        cap_mem_bytes = _parse_k8s_memory_bytes(cap.get("memory"))
        alloc_mem_bytes = _parse_k8s_memory_bytes(alloc.get("memory"))
        cap_ephem_bytes = _parse_k8s_memory_bytes(cap.get("ephemeral-storage"))
        alloc_ephem_bytes = _parse_k8s_memory_bytes(alloc.get("ephemeral-storage"))
        max_pods = int(float(alloc.get("pods") or cap.get("pods") or 0))
        used_pods = len(active_node_pods)

        labels = meta.get("labels") or {}
        if not node.get("nodegroupName") or node.get("nodegroupName") == "—":
            node["nodegroupName"] = labels.get("eks.amazonaws.com/nodegroup", "—")
        if not node.get("capacityType"):
            node["capacityType"] = labels.get("eks.amazonaws.com/capacityType", "ON_DEMAND")
        if not node.get("instanceType") and labels.get("node.kubernetes.io/instance-type"):
            node["instanceType"] = labels["node.kubernetes.io/instance-type"]

        raw_clean = {
            "apiVersion": knode.get("apiVersion", "v1"),
            "kind": knode.get("kind", "Node"),
            "metadata": meta,
            "spec": spec,
            "status": status,
        }

        node.update({
            "nodeName": kname,
            "k8sStatus": "Ready" if ready_cond.get("status") == "True" else ("NotReady" if ready_cond else "Unknown"),
            "createdAt": meta.get("creationTimestamp") or node.get("launchTime"),
            "lastTransitionTime": ready_cond.get("lastTransitionTime"),
            "kernelVersion": node_info.get("kernelVersion"),
            "osImage": node_info.get("osImage"),
            "operatingSystem": node_info.get("operatingSystem"),
            "architecture": node_info.get("architecture") or node.get("architecture"),
            "containerRuntimeVersion": node_info.get("containerRuntimeVersion"),
            "kubeletVersion": node_info.get("kubeletVersion"),
            "kubeProxyVersion": node_info.get("kubeProxyVersion"),
            "providerID": spec.get("providerID"),
            "podCIDRs": spec.get("podCIDRs") or [],
            "capacity": cap,
            "allocatable": alloc,
            "allocation": {
                "cpu": {
                    "capacityMillicores": round(cap_cpu_mc),
                    "allocatableMillicores": round(alloc_cpu_mc),
                    "systemReservedMillicores": max(0, round(cap_cpu_mc - alloc_cpu_mc)),
                    "workloadReservedMillicores": round(req_cpu_mc),
                    "availableMillicores": max(0, round(alloc_cpu_mc - req_cpu_mc)),
                },
                "memory": {
                    "capacityBytes": cap_mem_bytes,
                    "allocatableBytes": alloc_mem_bytes,
                    "systemReservedBytes": max(0, cap_mem_bytes - alloc_mem_bytes),
                    "workloadReservedBytes": req_mem_bytes,
                    "availableBytes": max(0, alloc_mem_bytes - req_mem_bytes),
                },
                "pods": {
                    "max": max_pods,
                    "used": used_pods,
                    "available": max(0, max_pods - used_pods),
                },
                "ephemeralStorage": {
                    "capacityBytes": cap_ephem_bytes,
                    "allocatableBytes": alloc_ephem_bytes,
                    "systemReservedBytes": max(0, cap_ephem_bytes - alloc_ephem_bytes),
                    "availableBytes": alloc_ephem_bytes,
                },
            },
            "conditions": conditions,
            "taints": spec.get("taints") or [],
            "labels": labels,
            "annotations": meta.get("annotations") or {},
            "addresses": status.get("addresses") or [],
            "podCount": len(node_pods),
            "rawNode": raw_clean,
        })
        return node

    merged: List[Dict[str, Any]] = []
    for ec2_item in ec2_nodes:
        knode = k8s_by_instance.get(str(ec2_item.get("instanceId") or "")) or k8s_by_ip.get(
            str(ec2_item.get("privateIpAddress") or "")
        )
        merged.append(_enrich_one(ec2_item, knode))

    # Append Kubernetes nodes that don't match an EC2 instance (e.g., EKS Auto Mode / Karpenter / Fargate)
    for kname, knode in k8s_nodes_map.items():
        if kname not in matched_k8s_names:
            prov_id = str((knode.get("spec") or {}).get("providerID") or "")
            inst_id = prov_id.rsplit("/", 1)[-1] if "/" in prov_id else kname
            labels = (knode.get("metadata") or {}).get("labels") or {}
            addrs = (knode.get("status") or {}).get("addresses") or []
            priv_ip = next((a.get("address") for a in addrs if a.get("type") == "InternalIP"), None)
            pub_ip = next((a.get("address") for a in addrs if a.get("type") == "ExternalIP"), None)
            stub = {
                "instanceId": inst_id,
                "name": kname,
                "nodegroupName": labels.get("eks.amazonaws.com/nodegroup", "—"),
                "instanceType": labels.get("node.kubernetes.io/instance-type"),
                "availabilityZone": labels.get("topology.kubernetes.io/zone"),
                "privateIpAddress": priv_ip,
                "publicIpAddress": pub_ip,
                "state": "running",
            }
            merged.append(_enrich_one(stub, knode))

    return merged


def _get_cluster_details_sync(
    connection: Any,
    x_user_email: str,
    cluster_name: str,
    account_id: Optional[str] = None,
    org_id: Optional[str] = None,
) -> Dict[str, Any]:
    region = connection.region or "us-east-1"
    eks = _pooled_boto_client("eks", connection, region=region, config=AWS_FAST_CFG)
    ec2 = _pooled_boto_client("ec2", connection, region=region, config=AWS_FAST_CFG)

    if not account_id:
        account_id = _pooled_boto_client("sts", connection, region=region, config=AWS_FAST_CFG).get_caller_identity()["Account"]

    local_wrapper = (
        state_manager.get_cluster_state(x_user_email, cluster_name, org_id=org_id)
        if org_id is not None
        else state_manager.get_cluster_state(x_user_email, cluster_name)
    )
    local_state = dict(local_wrapper.get("state", local_wrapper)) if local_wrapper else None

    try:
        cluster_info = eks.describe_cluster(name=cluster_name)["cluster"]
    except eks.exceptions.ResourceNotFoundException:
        if not local_state:
            raise HTTPException(status_code=404, detail=f"Cluster '{cluster_name}' not found in AWS or local state")
        return json.loads(
            json.dumps(
                {
                    "name": cluster_name,
                    "accountId": account_id,
                    "region": local_state.get("region", region),
                    "status": "NOT_AVAILABLE",
                    "stateStatus": "deleted",
                    "awsMissing": True,
                    "cluster": None,
                    "networking": {},
                    "nodegroups": [],
                    "workerNodes": [],
                    "pods": [],
                    "fargateProfiles": [],
                    "addons": [],
                    "updateHistory": [],
                    "localState": {
                        "lastUpdated": local_wrapper.get("last_updated") if local_wrapper else None,
                        "history": local_state.get("history", []),
                        "desiredState": local_state.get("desiredState"),
                        "differences": [],
                    },
                    "tags": {},
                },
                default=str,
            )
        )

    _cache_cluster_endpoint_info(connection, region, cluster_name, cluster_info, org_id=org_id)
    aws_region = cluster_info["arn"].split(":")[3]
    vpc_cfg = cluster_info.get("resourcesVpcConfig", {})
    vpc_id = vpc_cfg.get("vpcId")
    subnet_ids = vpc_cfg.get("subnetIds") or []
    sg_ids = list({*(vpc_cfg.get("securityGroupIds") or []), *([vpc_cfg["clusterSecurityGroupId"]] if vpc_cfg.get("clusterSecurityGroupId") else [])})

    def _fetch_nodegroups():
        ng_names = eks.list_nodegroups(clusterName=cluster_name).get("nodegroups", [])
        if not ng_names:
            return []
        local_eks = _pooled_boto_client("eks", connection, region=region, config=AWS_FAST_CFG)
        results = []
        for n in ng_names[:20]:
            ng = local_eks.describe_nodegroup(clusterName=cluster_name, nodegroupName=n)["nodegroup"]
            ng_updates = []
            try:
                upd_ids = local_eks.list_updates(name=cluster_name, nodegroupName=n).get("updateIds", [])
                for uid in upd_ids[:10]:
                    ng_updates.append(
                        local_eks.describe_update(name=cluster_name, nodegroupName=n, updateId=uid)["update"]
                    )
                ng_updates.sort(key=lambda u: str(u.get("createdAt", "")), reverse=True)
            except Exception:
                ng_updates = []
            ng["updateHistory"] = ng_updates
            results.append(ng)
        return results

    def _fetch_addons():
        addon_names = eks.list_addons(clusterName=cluster_name).get("addons", [])
        if not addon_names:
            return []
        local_eks = _pooled_boto_client("eks", connection, region=region, config=AWS_FAST_CFG)
        return [local_eks.describe_addon(clusterName=cluster_name, addonName=a)["addon"] for a in addon_names[:25]]

    def _fetch_fargate():
        fp_names = eks.list_fargate_profiles(clusterName=cluster_name).get("fargateProfileNames", [])
        if not fp_names:
            return []
        local_eks = _pooled_boto_client("eks", connection, region=region, config=AWS_FAST_CFG)
        return [local_eks.describe_fargate_profile(clusterName=cluster_name, fargateProfileName=f)["fargateProfile"] for f in fp_names[:10]]

    def _fetch_updates():
        upd_ids = eks.list_updates(name=cluster_name).get("updateIds", [])
        if not upd_ids:
            return []
        local_eks = _pooled_boto_client("eks", connection, region=region, config=AWS_FAST_CFG)
        updates = [local_eks.describe_update(name=cluster_name, updateId=uid)["update"] for uid in upd_ids[:15]]
        updates.sort(key=lambda u: str(u.get("createdAt", "")), reverse=True)
        return updates

    def _fetch_worker_nodes():
        try:
            local_ec2 = _pooled_boto_client("ec2", connection, region=region, config=AWS_FAST_CFG)
            resp = local_ec2.describe_instances(
                Filters=[
                    {"Name": "tag:eks:cluster-name", "Values": [cluster_name]},
                    {"Name": "instance-state-name", "Values": ["pending", "running", "stopping", "stopped"]},
                ]
            )
            nodes = []
            for res in resp.get("Reservations", []):
                for inst in res.get("Instances", []):
                    tags = {t.get("Key", ""): t.get("Value", "") for t in inst.get("Tags", [])}
                    nodes.append({
                        "instanceId": inst.get("InstanceId"),
                        "name": tags.get("Name") or inst.get("InstanceId"),
                        "nodegroupName": tags.get("eks:nodegroup-name", "—"),
                        "instanceType": inst.get("InstanceType"),
                        "capacityType": "SPOT" if inst.get("InstanceLifecycle") == "spot" else "ON_DEMAND",
                        "availabilityZone": inst.get("Placement", {}).get("AvailabilityZone"),
                        "subnetId": inst.get("SubnetId"),
                        "vpcId": inst.get("VpcId"),
                        "amiId": inst.get("ImageId"),
                        "architecture": inst.get("Architecture"),
                        "privateDnsName": inst.get("PrivateDnsName"),
                        "privateIpAddress": inst.get("PrivateIpAddress"),
                        "publicIpAddress": inst.get("PublicIpAddress"),
                        "state": inst.get("State", {}).get("Name", "unknown"),
                        "launchTime": inst.get("LaunchTime"),
                    })
            return nodes
        except Exception:
            return []

    def _fetch_networking():
        vpc_details = {}
        subnets_details = []
        sgs_details = []
        if vpc_id:
            try:
                vpcs = ec2.describe_vpcs(VpcIds=[vpc_id]).get("Vpcs", [])
                if vpcs:
                    v = vpcs[0]
                    vname = next((t["Value"] for t in v.get("Tags", []) if t["Key"] == "Name"), "")
                    vpc_details = {
                        "vpcId": vpc_id,
                        "name": vname or vpc_id,
                        "cidrBlock": v.get("CidrBlock"),
                        "isDefault": v.get("IsDefault", False),
                    }
            except Exception:
                vpc_details = {"vpcId": vpc_id}
        if subnet_ids:
            try:
                for sub in ec2.describe_subnets(SubnetIds=subnet_ids).get("Subnets", []):
                    sname = next((t["Value"] for t in sub.get("Tags", []) if t["Key"] == "Name"), "")
                    subnets_details.append({
                        "subnetId": sub["SubnetId"],
                        "name": sname or sub["SubnetId"],
                        "cidrBlock": sub.get("CidrBlock"),
                        "availabilityZone": sub.get("AvailabilityZone"),
                        "mapPublicIpOnLaunch": sub.get("MapPublicIpOnLaunch", False),
                        "isPublic": bool(sub.get("MapPublicIpOnLaunch", False)) or ("public" in sname.lower()),
                        "availableIpAddressCount": sub.get("AvailableIpAddressCount"),
                    })
            except Exception:
                subnets_details = [{"subnetId": s} for s in subnet_ids]
        if sg_ids:
            try:
                for sg in ec2.describe_security_groups(GroupIds=sg_ids).get("SecurityGroups", []):
                    sgs_details.append({
                        "groupId": sg["GroupId"],
                        "groupName": sg.get("GroupName", ""),
                        "description": sg.get("Description", ""),
                        "isClusterSecurityGroup": sg["GroupId"] == vpc_cfg.get("clusterSecurityGroupId"),
                    })
            except Exception:
                sgs_details = [{"groupId": g, "isClusterSecurityGroup": g == vpc_cfg.get("clusterSecurityGroupId")} for g in sg_ids]

        return {
            "vpc": vpc_details,
            "subnets": subnets_details,
            "securityGroups": sgs_details,
            "clusterSecurityGroupId": vpc_cfg.get("clusterSecurityGroupId"),
            "endpointPublicAccess": vpc_cfg.get("endpointPublicAccess"),
            "endpointPrivateAccess": vpc_cfg.get("endpointPrivateAccess"),
            "publicAccessCidrs": vpc_cfg.get("publicAccessCidrs", []),
            "kubernetesNetworkConfig": cluster_info.get("kubernetesNetworkConfig", {}),
        }

    def _fetch_k8s():
        return _fetch_k8s_runtime_sync(connection, cluster_name, cluster_info, aws_region)

    def _fetch_helm_releases():
        if cluster_info.get("status") != "ACTIVE":
            return []
        helm_bin = _resolve_helm_binary()
        endpoint = cluster_info.get("endpoint")
        ca_data = (cluster_info.get("certificateAuthority") or {}).get("data")
        if not helm_bin or not endpoint or not ca_data:
            return []
        tmpdir = tempfile.mkdtemp(prefix="tesserak_hl_")
        try:
            tmp_path = Path(tmpdir)
            kc_path = tmp_path / "kubeconfig"
            kc_path.write_text(build_eks_kubeconfig_yaml(cluster_name, endpoint, ca_data, aws_region))
            env = _isolated_helm_env(connection, kc_path, aws_region, tmp_path)
            proc = subprocess.run(
                [helm_bin, "list", "-A", "-o", "json", "--kubeconfig", str(kc_path)],
                capture_output=True,
                text=True,
                timeout=15,
                env=env,
                check=False,
            )
            if proc.returncode != 0:
                return []
            items = json.loads(proc.stdout or "[]")
            return items if isinstance(items, list) else []
        except Exception:
            return []
        finally:
            shutil.rmtree(tmpdir, ignore_errors=True)

    with ThreadPoolExecutor(max_workers=8) as pool:
        f_ng = pool.submit(_fetch_nodegroups)
        f_ad = pool.submit(_fetch_addons)
        f_fg = pool.submit(_fetch_fargate)
        f_up = pool.submit(_fetch_updates)
        f_net = pool.submit(_fetch_networking)
        f_nodes = pool.submit(_fetch_worker_nodes)
        f_k8s = pool.submit(_fetch_k8s)
        f_helm = pool.submit(_fetch_helm_releases)

        nodegroups = f_ng.result()
        addons = f_ad.result()
        fargate_profiles = f_fg.result()
        updates = f_up.result()
        networking = f_net.result()
        ec2_nodes = f_nodes.result()
        k8s_nodes_map, pods, k8s_warning = f_k8s.result()
        helm_releases = f_helm.result()

    # Build unified Community / Helm add-ons view combining live Helm releases + tracked/requested add-ons
    live_by_name = {str(rel.get("name") or "").lower(): rel for rel in helm_releases}
    tracked_results = {str(r.get("id") or "").lower(): r for r in (local_state or {}).get("communityAddons", []) if isinstance(r, dict)}
    requested_comm = [
        a for a in (((local_state or {}).get("desiredState") or {}).get("addons") or [])
        if isinstance(a, dict) and a.get("type") == "community"
    ]
    community_addons: List[Dict[str, Any]] = []
    seen_comm_ids: set = set()
    for a in requested_comm:
        aid = str(a.get("id") or "")
        cfg = _COMMUNITY_ADDON_REPOS.get(aid, {})
        preset = _COMMUNITY_ADDON_PRESETS.get(aid, {})
        rel_name = str(cfg.get("release") or aid).lower()
        live = live_by_name.get(rel_name) or live_by_name.get(aid.lower())
        tracked = tracked_results.get(aid.lower())
        seen_comm_ids.add(rel_name)
        if live:
            community_addons.append({
                "id": aid,
                "name": a.get("name") or aid,
                "releaseName": live.get("name"),
                "namespace": live.get("namespace"),
                "chart": live.get("chart"),
                "version": live.get("app_version") or live.get("chart") or a.get("version"),
                "requestedVersion": a.get("version"),
                "status": str(live.get("status") or "deployed").upper(),
                "source": "helm-live",
                "details": live.get("updated") or (tracked or {}).get("details") or "",
                "logs": (tracked or {}).get("logs") or "",
                "notes": (tracked or {}).get("notes") or "",
                "valuesYaml": (tracked or {}).get("valuesYaml") or "",
                "presetValuesYaml": preset.get("presetValuesYaml") or "",
                "accessHints": preset.get("accessHints") or [],
            })
        else:
            hist = _latest_addon_history_entry(local_state or {}, aid)
            community_addons.append({
                "id": aid,
                "name": a.get("name") or aid,
                "releaseName": cfg.get("release") or aid,
                "namespace": cfg.get("namespace") or "kube-system",
                "chart": cfg.get("chart") or aid,
                "version": a.get("version"),
                "requestedVersion": a.get("version"),
                "status": str((tracked or {}).get("status") or "NOT_INSTALLED").upper(),
                "source": "requested",
                "details": (tracked or {}).get("details") or hist.get("details") or "Selected during setup; click Install via Helm to deploy onto cluster.",
                "logs": (tracked or {}).get("logs") or hist.get("logs") or "",
                "notes": (tracked or {}).get("notes") or "",
                "valuesYaml": (tracked or {}).get("valuesYaml") or "",
                "presetValuesYaml": preset.get("presetValuesYaml") or "",
                "accessHints": preset.get("accessHints") or [],
            })
    for rel in helm_releases:
        rname = str(rel.get("name") or "").lower()
        if rname and rname not in seen_comm_ids:
            matched_id = next(
                (k for k, v in _COMMUNITY_ADDON_REPOS.items() if str(v.get("release") or k).lower() == rname),
                rname,
            )
            tracked = tracked_results.get(matched_id.lower())
            preset = _COMMUNITY_ADDON_PRESETS.get(matched_id, {})
            community_addons.append({
                "id": matched_id,
                "name": rel.get("name"),
                "releaseName": rel.get("name"),
                "namespace": rel.get("namespace"),
                "chart": rel.get("chart"),
                "version": rel.get("app_version") or rel.get("chart"),
                "status": str(rel.get("status") or "deployed").upper(),
                "source": "helm-live",
                "details": rel.get("updated") or "",
                "logs": (tracked or {}).get("logs") or "",
                "notes": (tracked or {}).get("notes") or "",
                "valuesYaml": (tracked or {}).get("valuesYaml") or "",
                "presetValuesYaml": preset.get("presetValuesYaml") or "",
                "accessHints": preset.get("accessHints") or [],
            })

    worker_nodes = _merge_nodes_and_compute_allocations(ec2_nodes, k8s_nodes_map, pods)

    aws_state = {
        "status": cluster_info["status"],
        "endpoint": cluster_info.get("endpoint"),
        "version": cluster_info.get("version"),
        "nodeGroups": nodegroups,
    }
    if not local_state:
        state_status = "missing_local"
        differences = ["missing_local_state"]
    else:
        comparison = (
            state_manager.compare_with_aws_state(x_user_email, cluster_name, aws_state, org_id=org_id)
            if org_id is not None
            else state_manager.compare_with_aws_state(x_user_email, cluster_name, aws_state)
        )
        state_status = "synced" if comparison.get("status") == "in_sync" else comparison.get("status", "unknown")
        differences = comparison.get("differences", [])

    payload = {
        "name": cluster_info["name"],
        "accountId": account_id,
        "region": aws_region,
        "status": cluster_info["status"],
        "stateStatus": state_status,
        "awsMissing": False,
        "cluster": {
            "name": cluster_info["name"],
            "arn": cluster_info.get("arn"),
            "createdAt": cluster_info.get("createdAt"),
            "version": cluster_info.get("version"),
            "platformVersion": cluster_info.get("platformVersion"),
            "endpoint": cluster_info.get("endpoint"),
            "roleArn": cluster_info.get("roleArn"),
            "status": cluster_info.get("status"),
            "certificateAuthority": cluster_info.get("certificateAuthority", {}).get("data"),
            "oidcIssuer": cluster_info.get("identity", {}).get("oidc", {}).get("issuer"),
            "logging": cluster_info.get("logging", {}).get("clusterLogging", []),
            "encryptionConfig": cluster_info.get("encryptionConfig", []),
            "accessConfig": cluster_info.get("accessConfig", {}),
            "upgradePolicy": cluster_info.get("upgradePolicy", {}),
            "health": cluster_info.get("health", {}),
        },
        "networking": networking,
        "nodegroups": nodegroups,
        "workerNodes": worker_nodes,
        "pods": pods,
        "k8sRuntimeWarning": k8s_warning,
        "fargateProfiles": fargate_profiles,
        "addons": addons,
        "communityAddons": community_addons,
        "updateHistory": updates,
        "localState": {
            "lastUpdated": local_wrapper.get("last_updated") if local_wrapper else None,
            "history": local_state.get("history", []) if local_state else [],
            "desiredState": local_state.get("desiredState") if local_state else None,
            "differences": differences,
        },
        "tags": cluster_info.get("tags", {}),
    }
    return json.loads(json.dumps(payload, default=str))


@app.get("/clusters/{cluster_name}", dependencies=[Depends(require_auth_if_configured)])
async def get_cluster_details(
    cluster_name: str,
    request: Request,
    account_id: Optional[str] = None,
):
    try:
        tenant = await resolve_tenant_context(request, allow_default_email=False)
        await _require_platform_scope(tenant, "clusters:read")
        connection = await _resolve_account_connection(tenant.user_email, account_id, org_id=tenant.org_id)
        _, _, resolved_account_id = await connection_manager.test_connection(connection, use_cache=True)
        return await asyncio.to_thread(
            _get_cluster_details_sync,
            connection,
            tenant.user_email,
            cluster_name,
            resolved_account_id,
            tenant.org_id,
        )
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


def _resolve_eks_node_role_arn(iam_client: Any, explicit_role: Optional[str] = None) -> str:
    if explicit_role and explicit_role.strip():
        return explicit_role.strip()
    env_role = os.getenv("EKS_NODE_ROLE_ARN", "").strip()
    if env_role:
        return env_role

    candidates = []
    for role in iam_client.list_roles(MaxItems=200).get("Roles", []):
        arn = role.get("Arn", "")
        if "/aws-service-role/" in arn:
            continue
        doc = json.dumps(role.get("AssumeRolePolicyDocument", {}))
        if "ec2.amazonaws.com" in doc:
            candidates.append((role.get("RoleName", ""), arn))

    for preferred in ("tesserakeksnodegrouprole", "amazoneksnoderole", "eks-node-role", "eksworkernoderole"):
        for rname, rarn in candidates:
            if rname.lower() == preferred:
                return rarn
    for rname, rarn in candidates:
        if "node" in rname.lower() or "worker" in rname.lower() or "eks" in rname.lower():
            try:
                attached = [p["PolicyArn"] for p in iam_client.list_attached_role_policies(RoleName=rname).get("AttachedPolicies", [])]
                if "arn:aws:iam::aws:policy/AmazonEKSWorkerNodePolicy" in attached:
                    return rarn
            except Exception:
                pass

    role_name = "TesserakEKSNodeGroupRole"
    try:
        existing = iam_client.get_role(RoleName=role_name)
        return existing["Role"]["Arn"]
    except iam_client.exceptions.NoSuchEntityException:
        pass

    trust_policy = json.dumps({
        "Version": "2012-10-17",
        "Statement": [{
            "Effect": "Allow",
            "Principal": {"Service": "ec2.amazonaws.com"},
            "Action": "sts:AssumeRole",
        }],
    })
    created = iam_client.create_role(
        RoleName=role_name,
        AssumeRolePolicyDocument=trust_policy,
        Description="EKS Worker Node Group Role managed by Tesserak",
    )
    for policy_arn in (
        "arn:aws:iam::aws:policy/AmazonEKSWorkerNodePolicy",
        "arn:aws:iam::aws:policy/AmazonEKS_CNI_Policy",
        "arn:aws:iam::aws:policy/AmazonEC2ContainerRegistryReadOnly",
    ):
        iam_client.attach_role_policy(RoleName=role_name, PolicyArn=policy_arn)
    time.sleep(6)
    return created["Role"]["Arn"]


def _create_nodegroup_sync(
    connection: Any,
    cluster_name: str,
    req: NodeGroupCreateRequest,
    user_email: str,
    region_override: Optional[str] = None,
    org_id: Optional[str] = None,
) -> Dict[str, Any]:
    if req.minSize > req.desiredSize or req.desiredSize > req.maxSize:
        raise HTTPException(
            status_code=400,
            detail="Scaling config must satisfy minSize <= desiredSize <= maxSize.",
        )

    region = region_override or connection.region or "us-east-1"
    eks = _pooled_boto_client("eks", connection, region=region, config=AWS_FAST_CFG)
    iam = _pooled_boto_client("iam", connection, region=region, config=AWS_FAST_CFG)
    ec2 = _pooled_boto_client("ec2", connection, region=region, config=AWS_FAST_CFG)

    cluster_info = eks.describe_cluster(name=cluster_name)["cluster"]
    subnets = [s for s in (req.subnets or []) if s] or (cluster_info.get("resourcesVpcConfig", {}).get("subnetIds") or [])
    if not subnets:
        raise HTTPException(status_code=400, detail="No subnets available on cluster for node group creation.")

    explicit_node_role = (req.nodeRoleArn or "").strip() or (getattr(connection, "nodeRoleArn", None) or "").strip() or None
    node_role_arn = _resolve_eks_node_role_arn(iam, explicit_node_role)
    instance_types = [i.strip() for i in (req.instanceTypes or ["t3.medium"]) if i.strip()] or ["t3.medium"]
    capacity_type = (req.capacityType or "ON_DEMAND").upper()

    ng_kwargs: Dict[str, Any] = {
        "clusterName": cluster_name,
        "nodegroupName": req.nodegroupName.strip(),
        "scalingConfig": {
            "minSize": req.minSize,
            "desiredSize": req.desiredSize,
            "maxSize": req.maxSize,
        },
        "subnets": subnets,
        "nodeRole": node_role_arn,
        "instanceTypes": instance_types,
        "capacityType": capacity_type,
        "tags": {"ManagedBy": "Tesserak"},
    }

    if req.amiManual and req.amiId and req.amiId.strip():
        lt_name = f"tesserak-{cluster_name}-{req.nodegroupName.strip()}-{int(time.time())}"[:128]
        lt_resp = ec2.create_launch_template(
            LaunchTemplateName=lt_name,
            LaunchTemplateData={
                "ImageId": req.amiId.strip(),
                "BlockDeviceMappings": [
                    {
                        "DeviceName": "/dev/xvda",
                        "Ebs": {"VolumeSize": max(20, int(req.diskSize)), "VolumeType": "gp3"},
                    }
                ],
            },
        )
        ng_kwargs["launchTemplate"] = {
            "id": lt_resp["LaunchTemplate"]["LaunchTemplateId"],
            "version": "$Latest",
        }
        ng_kwargs["amiType"] = "CUSTOM"
    else:
        eks_ami_enum = _SSM_AMI_TO_EKS_ENUM.get(req.amiType) or (
            req.amiType if req.amiType in set(_SSM_AMI_TO_EKS_ENUM.values()) else "AL2023_x86_64_STANDARD"
        )
        ng_kwargs["amiType"] = eks_ami_enum
        ng_kwargs["diskSize"] = max(20, int(req.diskSize))

    resp = eks.create_nodegroup(**ng_kwargs)
    ng = resp.get("nodegroup", {})
    if user_email:
        try:
            current_state = (
                state_manager.get_cluster_state(user_email, cluster_name, org_id=org_id)
                if org_id is not None
                else state_manager.get_cluster_state(user_email, cluster_name)
            ) or {
                "name": cluster_name,
                "region": region,
            }
            updated = state_data.record_state_change(
                current_state,
                "nodegroup_created",
                {"nodegroupName": req.nodegroupName.strip(), "instanceTypes": instance_types, "amiType": ng_kwargs.get("amiType"), "amiId": req.amiId, "subnets": subnets},
            )
            if org_id is not None:
                state_manager.save_cluster_state(user_email, cluster_name, updated, org_id=org_id)
            else:
                state_manager.save_cluster_state(user_email, cluster_name, updated)
        except Exception:
            pass
    invalidate_cluster_list_cache(user_email, org_id=org_id)
    return json.loads(json.dumps(ng, default=str))


# ---------------------------------------------------------------------------
# In-app cluster upgrade
#
# One hop per click, labelled with its target. The step list is derived per
# cluster from live state rather than a fixed sequence, because during and after
# a control-plane upgrade with node groups still behind, the control plane and
# the node groups disagree, and a hardcoded order would describe the wrong thing.
# ---------------------------------------------------------------------------


def _next_version_above(current: str, versions: List[str]) -> str:
    """The lowest version in `versions` strictly newer than `current`.

    An upgrade is one hop, so the plan targets the next version rather than the
    newest. A cluster that has fallen four minors behind gets 1.34, not 1.37, and
    clicks again to go further. Returns "" when nothing above exists.
    """
    if not current:
        return ""
    current_cmp = parse_version(current)
    candidates = [v for v in versions if v and parse_version(v) > current_cmp]
    if not candidates:
        return ""
    return min(candidates, key=lambda v: parse_version(v))


def _newer_compatible_addon_version(
    eks: Any,
    addon_name: str,
    installed: str,
    cluster_version: str,
) -> Any:
    """The newest version of an add-on that AWS will install on this cluster.

    Returns three different answers, and the difference between them is the point:

    * ``str``  -- there is a compatible version newer than what is installed.
    * ``False`` -- the installed version already is the newest compatible one.
    * ``None`` -- the question could not be answered, either because the
      compatibility catalog could not be read or because nothing in it names
      `cluster_version`.

    Collapsing the last two into one answer is what made this worth a helper of its
    own. A plan that reports "up to date" for an add-on whose catalog it failed to
    read is asserting something it never checked, and a plan that reports "up to
    date" for every add-on because the catalog is down hides real work.

    Only versions whose ``Compatibility.clusterVersion`` equals `cluster_version`
    are considered, for the same reason `_upgrade_addon_sync` rejects anything else
    before calling AWS: offering a version the update call would refuse is worse
    than offering none. Note that `Compatibility.defaultVersion` is not usable
    here -- it is a Boolean saying whether this is the default *for that cluster
    version*, not the newest, so picking on it selects the version AWS starts new
    clusters at rather than the newest one.
    """
    if not cluster_version:
        return None

    try:
        response = eks.describe_addon_versions(addonName=addon_name)
    except Exception as exc:
        logger.warning(f"could not read add-on versions for {addon_name}: {exc}")
        return None

    compatible: set = set()
    for entry in response.get("addons", []) or []:
        listed = entry.get("addonName")
        if listed and listed != addon_name:
            continue
        for version in entry.get("addonVersions", []) or []:
            for compat in version.get("compatibilities", []) or []:
                if compat.get("clusterVersion") != cluster_version:
                    continue
                candidate = version.get("addonVersion")
                if candidate:
                    compatible.add(candidate)

    if not compatible or not installed:
        return None

    newest = max(compatible, key=lambda v: parse_version(v))
    if parse_version(newest) <= parse_version(installed):
        return False
    return newest


def _addon_versions_compatible_with(
    eks: Any,
    addon_name: str,
    cluster_version: str,
) -> Optional[set]:
    """Every add-on version AWS lists as compatible with `cluster_version`.

    The distinction from `_newer_compatible_addon_version` is the answer when the
    catalog is unavailable. That helper returns `None` for "no newer version" and
    "could not read the catalog" alike, which is fine when picking a target and
    dangerous when refusing a rollback: one of those means the add-on is fine and
    the other means nothing was checked.

    Here `None` means only "could not read the catalog" (or no version to ask
    about). An **empty set** means the catalog was read and AWS lists nothing
    compatible, which is a fact about the add-on. Callers that refuse on this must
    treat `None` as unknown-and-therefore-not-a-reason, and `set()` as the real
    answer.

    `Compatibility.defaultVersion` is deliberately not consulted. It marks the
    version AWS starts new clusters at, which for a rollback would be a reasonable
    preference, but the rollback-readiness insight asks only whether *some* build is
    compatible, and picking the newest build below the installed one moves the
    add-on the shortest distance.
    """
    if not cluster_version:
        return None

    try:
        response = eks.describe_addon_versions(addonName=addon_name)
    except Exception as exc:
        logger.warning(f"could not read add-on versions for {addon_name}: {exc}")
        return None

    compatible: set = set()
    for entry in response.get("addons", []) or []:
        listed = entry.get("addonName")
        if listed and listed != addon_name:
            continue
        for version in entry.get("addonVersions", []) or []:
            for compat in version.get("compatibilities", []) or []:
                if compat.get("clusterVersion") != cluster_version:
                    continue
                candidate = version.get("addonVersion")
                if candidate:
                    compatible.add(candidate)
    return compatible


# Add-on statuses meaning AWS is mid-operation on this add-on. While one of these
# holds, `addonVersion` still reports the version the add-on is moving *away from*
# — the switch happens when the operation completes — so the compatibility catalog
# still offers the target and the row would otherwise look actionable.
_ADDON_IN_FLIGHT_STATUSES = frozenset({
    "UPDATE_IN_PROGRESS",
    "CREATE_IN_PROGRESS",
    "ROLLBACK_IN_PROGRESS",
})


class UpgradeStep(BaseModel):
    """One unit of work in an upgrade, derived from live state."""

    kind: str                       # control_plane | nodegroup | addon
    name: str = ""                  # node group or add-on name; label for the control plane
    nodegroupName: str = ""         # populated for kind="nodegroup"
    currentVersion: str = ""
    targetVersion: str = ""
    status: str = "not_applicable"  # available | in_progress | failed | not_applicable
    reason: str = ""                # set whenever the step cannot run


class UpgradePlanResponse(BaseModel):
    clusterName: str
    region: str
    accountId: str
    clusterStatus: str
    currentVersion: str
    latestVersion: str = ""
    upgradeAvailable: bool = False
    steps: List[UpgradeStep] = []
    # Reads that failed. An empty step list means something very different depending
    # on whether the read succeeded and found nothing, or was denied — and the two are
    # indistinguishable on the wire unless the plan says which happened. Every
    # category read in `_upgrade_plan_sync` was previously wrapped in a bare
    # `except Exception` that fell through to an empty list, so a denied call rendered
    # as "nothing to upgrade here".
    warnings: List[str] = []
    # Set when the plan could not be produced. The UI shows it rather than hiding
    # the control, matching the owner's decision for the rollback case.
    unavailableReason: str = ""


def _cluster_support_sync(
    connection: Any,
    cluster_name: str,
    region: Optional[str] = None,
) -> ClusterSupportResponse:
    """Where one cluster sits in its AWS support window.

    Reads the version from AWS rather than from local state, because local state is
    what drifts after an upgrade — the same reason the list re-reads it.
    """
    resolved_region = region or getattr(connection, "region", None) or "us-east-1"
    eks = _pooled_boto_client("eks", connection, region=resolved_region, config=AWS_FAST_CFG)
    cluster = eks.describe_cluster(name=cluster_name)["cluster"]
    version = cluster.get("version")

    catalog: Any = None
    try:
        catalog = _get_eks_supported_versions_sync(connection, resolved_region, include_all=True)
    except Exception as exc:
        logger.warning(f"support catalog unavailable for {cluster_name}: {exc}")

    support = _classify_support(version, catalog)
    if support is not None:
        return support
    # A cluster that exists is never a 404 for this read. A version absent from the
    # catalog, a degraded catalog and a version with no support dates all mean "we
    # do not know", which is a different thing from "no such cluster" and is worth
    # rendering as unknown rather than dropping the chip.
    return ClusterSupportResponse(state=eks_support.STATE_UNKNOWN, version=version)


@app.get(
    "/clusters/{cluster_name}/support",
    response_model=ClusterSupportResponse,
    dependencies=[Depends(require_auth_if_configured)],
)
async def get_cluster_support(
    cluster_name: str,
    request: Request,
    account_id: Optional[str] = None,
    region: Optional[str] = None,
):
    """Where this cluster sits in its AWS support window.

    The Clusters list carries `support` on each row; the cluster workspace does not
    go through that endpoint, so it needs its own read. A separate route rather than
    a field on the Kubernetes summary because the summary lives in
    `cluster_explorer.py`, which cannot import the catalog fetcher in `main.py`
    without an import cycle, and re-deriving the six-state partition in the browser
    would put a second implementation of it in TypeScript where it would need
    reimplementing and re-testing.
    """
    tenant = await resolve_tenant_context(request, allow_default_email=False)
    await _require_platform_scope(tenant, "clusters:read")
    connection = await _resolve_account_connection(tenant.user_email, account_id, org_id=tenant.org_id)
    return await asyncio.to_thread(_cluster_support_sync, connection, cluster_name, region)


@app.get(
    "/clusters/{cluster_name}/upgrade-plan",
    response_model=UpgradePlanResponse,
    dependencies=[Depends(require_auth_if_configured)],
)
async def get_cluster_upgrade_plan(
    cluster_name: str,
    request: Request,
    account_id: Optional[str] = None,
):
    """Describe what upgrading this cluster would do, without changing anything.

    This is the read the upgrade button is built from. It does not raise for an
    unsupported shape: a cluster that cannot be upgraded gets a plan carrying
    reasons, because a silently missing control is worse than a disabled one with
    an explanation.
    """
    tenant = await resolve_tenant_context(request, allow_default_email=False)
    await _require_platform_scope(tenant, "clusters:read")
    connection = await _resolve_account_connection(tenant.user_email, account_id, org_id=tenant.org_id)
    return await asyncio.to_thread(_upgrade_plan_sync, connection, cluster_name)


def _upgrade_plan_sync(connection: Any, cluster_name: str) -> UpgradePlanResponse:
    region = getattr(connection, "region", None) or "us-east-1"

    account_id = ""
    try:
        sts = _pooled_boto_client("sts", connection, region=region, config=AWS_FAST_CFG)
        account_id = sts.get_caller_identity().get("Account", "") or ""
    except Exception:
        pass

    eks = _pooled_boto_client("eks", connection, region=region, config=AWS_FAST_CFG)
    cluster = eks.describe_cluster(name=cluster_name)["cluster"]
    current = cluster.get("version") or ""
    status = cluster.get("status") or ""

    plan = UpgradePlanResponse(
        clusterName=cluster_name,
        region=region,
        accountId=account_id,
        clusterStatus=status,
        currentVersion=current,
    )

    if status != "ACTIVE":
        plan.unavailableReason = f"Cluster is {status or 'UNKNOWN'}; upgrades require an ACTIVE cluster."
        return plan

    try:
        supported = _get_eks_supported_versions_sync(connection, region)
    except Exception as exc:
        plan.unavailableReason = f"Could not read the EKS version catalog: {exc}"
        return plan

    latest = supported.get("latest") or ""
    plan.latestVersion = latest
    if not latest:
        plan.unavailableReason = "No supported target version could be determined."
        return plan

    # Read failures accumulate here and are sent with the plan. Every category read
    # below is best-effort — one denied call must not blank the whole plan, which is
    # the part that carries the control plane hop — but best-effort is not the same as
    # silent, and a caller cannot tell a failed read from an empty one.
    warnings: List[str] = []

    # One hop per click, so the target is the NEXT version above the cluster's, not
    # the newest available. Offering `latest` would put a four-minor jump on a button
    # for a cluster that has fallen behind, and AWS's own documentation is silent on
    # whether a control plane may skip minor versions -- rollback is explicitly one
    # minor version, upgrade is not stated either way. Targeting the next version is
    # correct under both readings and is what "one hop" means.
    catalog = [v.get("version") for v in supported.get("versions", []) if v.get("version")]
    target = _next_version_above(current, catalog) or latest

    # A current control plane does not make a current cluster. This used to return
    # here the moment the control plane reached the newest version, before any node
    # group or add-on step was derived -- so the plan answered "already on the latest
    # supported version" with zero steps for a cluster whose node group sat a minor
    # version behind. That is the normal state immediately after a successful
    # control plane upgrade, and the dialog's own text tells the operator to work
    # down the node groups at exactly that moment. Node groups and add-ons are listed
    # as work even when the control plane is done; only the control-plane step is
    # withheld.
    control_plane_current = bool(current) and parse_version(latest) <= parse_version(current)
    if not control_plane_current:
        plan.steps.append(UpgradeStep(
            kind="control_plane",
            name="Control plane",
            currentVersion=current,
            targetVersion=target,
            status="available",
        ))

    # Node groups legitimately lag the control plane -- kubelet may sit up to three
    # minor versions behind on 1.28+ -- so only groups actually behind the target
    # are listed. A group already at the target is not a step.
    #
    # A group that cannot take a version change is listed as not_applicable with its
    # reason rather than omitted. Omitting it would make the plan claim the fleet is
    # current when the group is in fact behind, which is worse than showing work the
    # upgrade path will refuse.
    # A category that could not be read produces the same `plan.steps` as a category
    # with nothing in it, so without recording the failure the plan reports "no node
    # group work" for a cluster whose node groups were never looked at. Unlike the
    # rollback plan this does not have to refuse: an upgrade step is opt-in per row,
    # so an incomplete plan is a caveat to show rather than a hazard to block.
    try:
        group_names = eks.list_nodegroups(clusterName=cluster_name).get("nodegroups", []) or []
    except Exception as exc:
        group_names = []
        warnings.append(f"Could not list node groups: {exc}")

    unreadable_groups: List[str] = []
    for ng_name in group_names:
        try:
            ng = eks.describe_nodegroup(clusterName=cluster_name, nodegroupName=ng_name)["nodegroup"]
        except Exception as exc:
            unreadable_groups.append(ng_name)
            logger.warning(f"could not read node group {ng_name} of {cluster_name}: {exc}")
            continue
        ng_version = ng.get("version") or ""
        behind = bool(ng_version) and parse_version(ng_version) < parse_version(target)
        if not behind:
            continue

        lt = ng.get("launchTemplate") or {}
        uses_lt = bool(lt.get("id") or lt.get("name"))
        ng_status = ng.get("status") or ""
        if uses_lt:
            plan.steps.append(UpgradeStep(
                kind="nodegroup",
                name=ng_name,
                nodegroupName=ng_name,
                currentVersion=ng_version,
                targetVersion=target,
                status="not_applicable",
                reason="Deployed with a launch template; update the template's version instead.",
            ))
            continue
        if ng_status and ng_status not in ("ACTIVE", "DEGRADED", "CREATE_FAILED", "UPDATE_FAILED"):
            plan.steps.append(UpgradeStep(
                kind="nodegroup",
                name=ng_name,
                nodegroupName=ng_name,
                currentVersion=ng_version,
                targetVersion=target,
                status="not_applicable",
                reason=f"Node group is {ng_status}; wait for it to settle.",
            ))
            continue
        if behind:
            plan.steps.append(UpgradeStep(
                kind="nodegroup",
                name=ng_name,
                nodegroupName=ng_name,
                currentVersion=ng_version,
                targetVersion=target,
                status="available",
            ))

    # Add-ons are the third step, and the only one AWS never rolls back. The version
    # an add-on can move to is decided by AWS against the cluster's Kubernetes
    # version, so which cluster version to ask about matters: after the control plane
    # hop in this same plan the cluster is at `target`, and when the control plane is
    # already current it stays at `current`. Asking about `target` in the second case
    # would ask about a version the cluster is not on and get an empty catalog back.
    addon_cluster_version = current if control_plane_current else target

    try:
        addon_names = eks.list_addons(clusterName=cluster_name).get("addons", []) or []
    except Exception as exc:
        addon_names = []
        warnings.append(f"Could not list add-ons: {exc}")

    unreadable_addons: List[str] = []
    for addon_name in addon_names:
        try:
            addon = eks.describe_addon(clusterName=cluster_name, addonName=addon_name)["addon"]
        except Exception as exc:
            unreadable_addons.append(addon_name)
            logger.warning(f"could not read add-on {addon_name} of {cluster_name}: {exc}")
            continue
        installed = addon.get("addonVersion") or ""
        newer = _newer_compatible_addon_version(eks, addon_name, installed, addon_cluster_version)

        addon_state = (addon.get("status") or "").strip().upper()
        if addon_state in _ADDON_IN_FLIGHT_STATUSES:
            # An update is already running. Reporting this row as "available" is
            # what let an operator click Update repeatedly: the POST returns as
            # soon as AWS accepts the request, but the add-on does not reach its
            # target for minutes, so the plan kept offering a row that was already
            # being actioned. Observed on tesserak, where two coredns updates were
            # created for one intent.
            plan.steps.append(UpgradeStep(
                kind="addon",
                name=addon_name,
                currentVersion=installed,
                targetVersion=newer if isinstance(newer, str) else "",
                status="in_progress",
                reason=f"An update is already running (add-on status {addon_state}).",
            ))
            continue

        if newer is False:
            # Nothing to report. An add-on already at the newest version is not
            # behind, so it is not a step -- listing it would put a row of "already
            # up to date" in front of every operator on a current cluster, which is
            # noise rather than a plan. This is the one status that is omitted;
            # a node group that is behind but cannot move is kept, because omitting
            # that would claim the fleet is current when it is not.
            continue
        if not isinstance(newer, str):
            # Genuinely unknown: the compatibility catalog could not be read, or
            # nothing in it names this cluster's version. There may be work here and
            # there is no way to tell, so it is listed as such rather than dropped.
            plan.steps.append(UpgradeStep(
                kind="addon",
                name=addon_name,
                currentVersion=installed,
                targetVersion="",
                status="not_applicable",
                reason=(
                    "Could not determine a compatible version; AWS resolves the "
                    "newest one when you update."
                ),
            ))
            continue
        plan.steps.append(UpgradeStep(
            kind="addon",
            name=addon_name,
            currentVersion=installed,
            targetVersion=newer,
            status="available",
        ))

    if unreadable_groups:
        warnings.append(
            f"Could not read {len(unreadable_groups)} node group(s): "
            + ", ".join(unreadable_groups)
            + ". They are not in the list below."
        )
    if unreadable_addons:
        warnings.append(
            f"Could not read {len(unreadable_addons)} add-on(s): "
            + ", ".join(unreadable_addons)
            + ". They are not in the list below."
        )

    # `upgradeAvailable` now means "there is work here", not "the control plane is
    # behind". Derived from the steps rather than asserted, so a plan can never claim
    # work it does not list.
    plan.upgradeAvailable = any(s.status == "available" for s in plan.steps)
    # A plan with nothing available AND something unreadable is not "already current"
    # — it is "unknown". Saying so beats letting the operator read the empty step list
    # as a clean bill of health.
    if warnings and not plan.upgradeAvailable and not plan.unavailableReason:
        plan.unavailableReason = (
            "Some of this cluster could not be read, so the plan is incomplete. "
            "See the warnings below."
        )
    if not plan.steps and not plan.unavailableReason:
        plan.unavailableReason = (
            "This cluster is already on the latest supported version, and none of its "
            "node groups or add-ons are behind."
        )
    plan.warnings = warnings
    return plan


class ClusterUpgradeRequest(BaseModel):
    """One hop. `targetVersion` is required so a stale UI cannot upgrade to
    something other than what the button said it would."""

    targetVersion: str
    force: bool = False


class ClusterUpgradeResponse(BaseModel):
    clusterName: str
    fromVersion: str
    toVersion: str
    updateId: str = ""
    status: str = ""
    forced: bool = False


def _record_mutation(
    *,
    org_id: Optional[str],
    user_email: str,
    account_id: str,
    region: str,
    cluster_name: str,
    mutation_type: str,
    from_version: str,
    to_version: str,
    aws_update_id: str = "",
    status: str = "initiated",
    detail: str = "",
) -> str:
    """Write ONE audit row before the AWS call and return its id.

    The row is written before the call so a mutation that lands at AWS but fails
    afterwards is still attributable, then updated in place by
    `_update_mutation_status` when the outcome is known. Returning the id is what
    makes that possible; an earlier version appended a second row on success
    instead, so one upgrade produced two records for a single mutation.

    Never raises: losing the audit row must not lose the operation the user asked
    for, but it is logged loudly when it happens. Returns "" on failure.
    """
    row_id = f"mut_{uuid.uuid4().hex}"
    try:
        with get_db().session_scope() as session:
            session.add(ClusterMutationRecord(
                id=row_id,
                org_id=org_id,
                user_email=user_email,
                account_id=account_id,
                region=region,
                cluster_name=cluster_name,
                mutation_type=mutation_type,
                from_version=from_version or "",
                to_version=to_version or "",
                aws_update_id=aws_update_id or "",
                status=status,
                detail=detail or "",
            ))
        return row_id
    except Exception as exc:
        logger.error(f"cluster mutation audit write failed for {cluster_name}: {exc}")
        return ""


def _update_mutation_status(update_id: str, status: str, detail: str = "") -> None:
    try:
        with get_db().session_scope() as session:
            row = session.get(ClusterMutationRecord, update_id)
            if row is None:
                return
            row.status = status
            if detail:
                row.detail = detail
    except Exception as exc:
        logger.error(f"cluster mutation status update failed for {update_id}: {exc}")


@app.post(
    "/clusters/{cluster_name}/upgrade",
    response_model=ClusterUpgradeResponse,
    dependencies=[Depends(require_auth_if_configured)],
)
async def upgrade_cluster_version(
    cluster_name: str,
    payload: ClusterUpgradeRequest,
    request: Request,
    account_id: Optional[str] = None,
):
    """Upgrade one hop of the control plane.

    The target is caller-supplied and re-validated server-side against the live
    cluster and the supported catalog, so a button rendered from a stale plan
    cannot move a cluster somewhere it should not go.
    """
    tenant = await resolve_tenant_context(request, allow_default_email=False)
    await _require_platform_scope(tenant, "clusters:write")
    connection = await _resolve_account_connection(tenant.user_email, account_id, org_id=tenant.org_id)
    return await asyncio.to_thread(
        _upgrade_cluster_sync,
        connection,
        cluster_name,
        payload,
        tenant.user_email,
        tenant.org_id,
    )


def _upgrade_cluster_sync(
    connection: Any,
    cluster_name: str,
    payload: ClusterUpgradeRequest,
    user_email: str,
    org_id: Optional[str],
) -> ClusterUpgradeResponse:
    region = getattr(connection, "region", None) or "us-east-1"
    target = (payload.targetVersion or "").strip()
    if not target:
        raise HTTPException(status_code=400, detail="targetVersion is required.")

    eks = _pooled_boto_client("eks", connection, region=region, config=AWS_FAST_CFG)
    cluster = eks.describe_cluster(name=cluster_name)["cluster"]
    current = cluster.get("version") or ""

    if cluster.get("status") != "ACTIVE":
        raise HTTPException(
            status_code=409,
            detail=f"Cluster is {cluster.get('status') or 'UNKNOWN'}; it must be ACTIVE to upgrade.",
        )

    supported = _get_eks_supported_versions_sync(connection, region)
    allowed = {v.get("version") for v in supported.get("versions", []) if v.get("version")}
    if target not in allowed:
        raise HTTPException(
            status_code=400,
            detail=f"{target} is not a supported EKS version. Supported: {', '.join(sorted(allowed))}.",
        )

    if parse_version(target) <= parse_version(current):
        raise HTTPException(
            status_code=400,
            detail=f"{target} is not newer than the cluster's current version {current}. "
                   f"Rollback is a separate operation.",
        )

    account_id = ""
    try:
        sts = _pooled_boto_client("sts", connection, region=region, config=AWS_FAST_CFG)
        account_id = sts.get_caller_identity().get("Account", "") or ""
    except Exception:
        pass

    # Two guards before anything is written. The slot stops a double-submit
    # colliding; the in-flight check stops a click that arrives after the first
    # update has already started and AWS would reject it opaquely.
    slot_key = f"{cluster_name}:control_plane"
    conflict = _claim_mutation(slot_key)
    if conflict:
        raise HTTPException(status_code=409, detail=conflict)
    inflight = _inflight_update_message(eks, cluster_name)
    if inflight:
        _release_mutation(slot_key)
        raise HTTPException(status_code=409, detail=inflight)

    # One row per mutation, written before the AWS call and updated in place once
    # the outcome is known. If the call lands at AWS and everything after it fails,
    # the attempt is still on the record with the actor and the version pair.
    mutation_row_id = _record_mutation(
        org_id=org_id,
        user_email=user_email,
        account_id=account_id,
        region=region,
        cluster_name=cluster_name,
        mutation_type="cluster_upgrade",
        from_version=current,
        to_version=target,
        status="initiated",
        detail="forced" if payload.force else "",
    )

    kwargs: Dict[str, Any] = {"name": cluster_name, "version": target}
    if payload.force:
        kwargs["force"] = True

    try:
        resp = eks.update_cluster_version(**kwargs)
    except Exception as exc:
        _release_mutation(slot_key)
        if mutation_row_id:
            _update_mutation_status(mutation_row_id, "failed", str(exc))
        raise HTTPException(status_code=400, detail=f"Upgrade failed: {exc}")

    # Released here rather than held for the update's duration. The slot covers
    # the race between two simultaneous starts; "an update is already running" is
    # the in-flight check's job, and holding the slot would block legitimate work
    # for the whole TTL after a successful start.
    _release_mutation(slot_key)

    update = resp.get("update") or {}
    update_id = update.get("id") or ""
    # Fill the row written above rather than appending a second one.
    if mutation_row_id:
        _update_mutation_status(
            mutation_row_id, "initiated",
            f"aws update {update_id} {update.get('status') or ''}".strip(),
        )
        try:
            with get_db().session_scope() as session:
                row = session.get(ClusterMutationRecord, mutation_row_id)
                if row is not None:
                    row.aws_update_id = update_id
        except Exception as exc:
            logger.error(f"cluster mutation update-id write failed: {exc}")
    invalidate_cluster_list_cache(user_email, org_id=org_id)

    return ClusterUpgradeResponse(
        clusterName=cluster_name,
        fromVersion=current,
        toVersion=target,
        updateId=update_id,
        status=update.get("status") or "",
        forced=bool(payload.force),
    )


@app.get(
    "/clusters/{cluster_name}/upgrade-status",
    dependencies=[Depends(require_auth_if_configured)],
)
async def get_cluster_upgrade_status(
    cluster_name: str,
    request: Request,
    update_id: str,
    account_id: Optional[str] = None,
):
    """Poll one AWS update. Status comes from AWS, not from Tesserak state, so a
    backend restart does not lose the answer."""
    tenant = await resolve_tenant_context(request, allow_default_email=False)
    await _require_platform_scope(tenant, "clusters:read")
    connection = await _resolve_account_connection(tenant.user_email, account_id, org_id=tenant.org_id)

    region = getattr(connection, "region", None) or "us-east-1"

    def _read() -> Dict[str, Any]:
        eks = _pooled_boto_client("eks", connection, region=region, config=AWS_FAST_CFG)
        return eks.describe_update(name=cluster_name, updateId=update_id)

    try:
        return await asyncio.to_thread(_read)
    except Exception as exc:
        raise HTTPException(status_code=400, detail=f"Could not read update {update_id}: {exc}")


@app.post("/clusters/{cluster_name}/nodegroups", dependencies=[Depends(require_auth_if_configured)])
async def create_cluster_nodegroup(
    cluster_name: str,
    payload: NodeGroupCreateRequest,
    request: Request,
    account_id: Optional[str] = None,
):
    try:
        tenant = await resolve_tenant_context(request, allow_default_email=False)
        await _require_platform_scope(tenant, "clusters:nodegroups")
        connection = await _resolve_account_connection(tenant.user_email, account_id, org_id=tenant.org_id)
        return await asyncio.to_thread(
            _create_nodegroup_sync,
            connection,
            cluster_name,
            payload,
            tenant.user_email,
            None,
            tenant.org_id,
        )
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=400, detail=f"Node group creation failed: {str(e)}")


_TAINT_EFFECT_TO_EKS = {
    "noschedule": "NO_SCHEDULE",
    "prefernotschedule": "PREFER_NO_SCHEDULE",
    "prefernoschedule": "PREFER_NO_SCHEDULE",
    "noexecute": "NO_EXECUTE",
}


def _build_nodegroup_config_update(current: Dict[str, Any], payload: NodeGroupUpdateRequest) -> Dict[str, Any]:
    """Diff desired state against the live node group and return UpdateNodegroupConfig kwargs.

    Only sections with a real delta are sent. An unchanged scalingConfig would otherwise be
    re-submitted on every label-only save, and an updateConfig without a count-or-percentage
    is rejected by EKS.
    """
    kwargs: Dict[str, Any] = {}
    current_scaling = current.get("scalingConfig") or {}

    if payload.minSize is not None or payload.desiredSize is not None or payload.maxSize is not None:
        min_size = payload.minSize if payload.minSize is not None else int(current_scaling.get("minSize", 1))
        desired_size = payload.desiredSize if payload.desiredSize is not None else int(current_scaling.get("desiredSize", 2))
        max_size = payload.maxSize if payload.maxSize is not None else int(current_scaling.get("maxSize", 4))
        if min_size > desired_size or desired_size > max_size:
            raise HTTPException(
                status_code=400,
                detail="Scaling config must satisfy minSize <= desiredSize <= maxSize.",
            )
        if (min_size, desired_size, max_size) != (
            int(current_scaling.get("minSize", min_size)),
            int(current_scaling.get("desiredSize", desired_size)),
            int(current_scaling.get("maxSize", max_size)),
        ):
            kwargs["scalingConfig"] = {"minSize": min_size, "desiredSize": desired_size, "maxSize": max_size}

    if payload.labels is not None:
        current_labels = current.get("labels") or {}
        add_or_update = {k: v for k, v in payload.labels.items() if current_labels.get(k) != v}
        remove_labels = [k for k in current_labels if k not in payload.labels]
        if add_or_update or remove_labels:
            labels_payload: Dict[str, Any] = {}
            if add_or_update:
                labels_payload["addOrUpdateLabels"] = add_or_update
            if remove_labels:
                labels_payload["removeLabels"] = remove_labels
            kwargs["labels"] = labels_payload

    if payload.taints is not None:
        def _taint_tuple(t: Any) -> tuple:
            return (str(t.get("key", "")), str(t.get("value", "") or ""), str(t.get("effect", "")).upper())

        current_taints = {_taint_tuple(t) for t in (current.get("taints") or [])}
        desired_taints = set()
        for t in payload.taints:
            normalized = _TAINT_EFFECT_TO_EKS.get(str(t.effect).strip().lower(), str(t.effect).strip().upper())
            desired_taints.add((str(t.key), str(t.value or ""), normalized))
        add_or_update_taints = [
            {"key": k, "value": v, "effect": e} for (k, v, e) in sorted(desired_taints - current_taints)
        ]
        remove_taints = [
            {"key": k, "value": v, "effect": e} for (k, v, e) in sorted(current_taints - desired_taints)
        ]
        if add_or_update_taints or remove_taints:
            taints_payload: Dict[str, Any] = {}
            if add_or_update_taints:
                taints_payload["addOrUpdateTaints"] = add_or_update_taints
            if remove_taints:
                taints_payload["removeTaints"] = remove_taints
            kwargs["taints"] = taints_payload

    if (
        payload.maxUnavailable is not None
        or payload.maxUnavailablePercentage is not None
        or payload.updateStrategy is not None
    ):
        current_update = current.get("updateConfig") or {}
        update_config: Dict[str, Any] = {}
        # EKS requires a count or a percentage. Honour whichever the payload supplies so a
        # user can switch modes; fall back to the group's current form only when the payload
        # names neither, because sending updateConfig without one is rejected.
        if payload.maxUnavailable is not None:
            update_config["maxUnavailable"] = int(payload.maxUnavailable)
        elif payload.maxUnavailablePercentage is not None:
            update_config["maxUnavailablePercentage"] = int(payload.maxUnavailablePercentage)
        elif current_update.get("maxUnavailablePercentage") is not None:
            update_config["maxUnavailablePercentage"] = int(current_update["maxUnavailablePercentage"])
        else:
            update_config["maxUnavailable"] = int(current_update.get("maxUnavailable", 1))
        if payload.updateStrategy is not None:
            update_config["updateStrategy"] = str(payload.updateStrategy).strip().upper()
        elif current_update.get("updateStrategy"):
            update_config["updateStrategy"] = current_update["updateStrategy"]
        kwargs["updateConfig"] = update_config

    if payload.nodeRepairEnabled is not None:
        current_repair = current.get("nodeRepairConfig") or {}
        if bool(current_repair.get("enabled")) != bool(payload.nodeRepairEnabled):
            kwargs["nodeRepairConfig"] = {"enabled": bool(payload.nodeRepairEnabled)}

    return kwargs


class NodeGroupUpgradeRequest(BaseModel):
    """One node group version update.

    `targetVersion` is optional. Omitting it asks EKS to refresh the node group to
    the latest AMI of its *current* Kubernetes version, which is a different
    operation from a version change and is what AWS does when `version` is absent.
    Tesserak only sends `version` when the caller named one.
    """

    targetVersion: Optional[str] = None
    force: bool = False


class NodeGroupUpgradeResponse(BaseModel):
    clusterName: str
    nodegroupName: str
    fromVersion: str
    toVersion: str
    updateId: str = ""
    status: str = ""
    forced: bool = False


def _upgrade_nodegroup_sync(
    connection: Any,
    cluster_name: str,
    nodegroup_name: str,
    payload: NodeGroupUpgradeRequest,
    user_email: str,
    org_id: Optional[str],
) -> NodeGroupUpgradeResponse:
    region = getattr(connection, "region", None) or "us-east-1"
    eks = _pooled_boto_client("eks", connection, region=region, config=AWS_FAST_CFG)

    cluster = eks.describe_cluster(name=cluster_name)["cluster"]
    if cluster.get("status") != "ACTIVE":
        raise HTTPException(
            status_code=409,
            detail=f"Cluster is {cluster.get('status') or 'UNKNOWN'}; it must be ACTIVE to upgrade a node group.",
        )

    ng = eks.describe_nodegroup(clusterName=cluster_name, nodegroupName=nodegroup_name)["nodegroup"]
    current = ng.get("version") or ""
    ng_status = ng.get("status") or ""

    # A node group mid-update cannot take another. Starting one would either be
    # rejected by AWS or, worse, accepted and race the in-flight rollout.
    if ng_status not in ("ACTIVE", "DEGRADED", "CREATE_FAILED", "UPDATE_FAILED"):
        raise HTTPException(
            status_code=409,
            detail=f"Node group is {ng_status or 'UNKNOWN'}; wait for it to settle before updating.",
        )

    target = (payload.targetVersion or "").strip()
    launch_template = ng.get("launchTemplate") or {}
    uses_launch_template = bool(launch_template.get("id") or launch_template.get("name"))

    if target:
        # A downgrade goes through to AWS. This used to raise a 400 here, on the
        # reading of the `UpdateNodegroupVersion` API reference that "you cannot roll
        # back a node group to an earlier Kubernetes version". That reading is wrong,
        # and the wrongness was load-bearing in two directions.
        #
        # The rollback design routed around this call by telling operators to create a
        # replacement node group at the older version instead. `CreateNodegroup` does
        # not permit that either — "the Kubernetes version of the cluster is used, and
        # this is the only accepted specified value" — so the workaround was never
        # executable, and the dialog was sending people to do something impossible.
        #
        # Verified 2026-12-15 against the live API, cluster `tesserak` in us-east-1: a
        # node group at 1.37 on a 1.37 control plane was rolled back to 1.36 with
        # `UpdateNodegroupVersion`, the update ran to a terminal state in about seven
        # minutes, and the group returned ACTIVE with no health issues and no drain
        # failure. AWS's rollback guide documents this as the required preceding step
        # ("You must roll back your managed node groups to the previous version before
        # rolling back the control plane"). The two AWS sources disagree, and the
        # guide is the one that holds.
        #
        # Deliberately NOT guarded: whether a downgrade is accepted outside the 7-day
        # control-plane rollback window, or further back than one minor version. Only
        # the N-1, inside-window case was tested. A bound invented from the kubelet
        # skew policy would refuse calls that may well succeed, and this codebase's
        # rule for refusing early is that Tesserak knows AWS will refuse — not that
        # it guesses. Anything outside what was verified is left for AWS to reject.

        # AWS: "If you specify launchTemplate, and your launch template uses a custom
        # AMI, then don't specify version, or the node group update will fail."
        # A launch-template group can still take a version when the template points
        # at the EKS-optimised AMI, but that cannot be determined read-only here, so
        # the safe reading is to refuse and name the cause rather than send a call
        # AWS will reject with an opaque error.
        if uses_launch_template:
            raise HTTPException(
                status_code=400,
                detail=(
                    f"Node group '{nodegroup_name}' was deployed with a launch template. "
                    f"EKS only accepts a Kubernetes version change for such a group when "
                    f"the template uses the EKS-optimised AMI, which cannot be verified "
                    f"read-only. Update the launch template's version instead."
                ),
            )
    elif not current:
        raise HTTPException(
            status_code=400,
            detail="The node group reports no Kubernetes version, so no target can be derived.",
        )

    account_id = ""
    try:
        sts = _pooled_boto_client("sts", connection, region=region, config=AWS_FAST_CFG)
        account_id = sts.get_caller_identity().get("Account", "") or ""
    except Exception:
        pass

    slot_key = f"{cluster_name}:nodegroup:{nodegroup_name}"
    conflict = _claim_mutation(slot_key)
    if conflict:
        raise HTTPException(status_code=409, detail=conflict)

    mutation_row_id = _record_mutation(
        org_id=org_id,
        user_email=user_email,
        account_id=account_id,
        region=region,
        cluster_name=cluster_name,
        mutation_type="nodegroup_upgrade",
        from_version=current,
        to_version=target or current,
        status="initiated",
        detail=("forced" if payload.force else "") + ("; ami refresh" if not target else ""),
    )

    kwargs: Dict[str, Any] = {"clusterName": cluster_name, "nodegroupName": nodegroup_name}
    if target:
        kwargs["version"] = target
    if payload.force:
        kwargs["force"] = True

    try:
        resp = eks.update_nodegroup_version(**kwargs)
    except Exception as exc:
        _release_mutation(slot_key)
        if mutation_row_id:
            _update_mutation_status(mutation_row_id, "failed", str(exc))
        raise HTTPException(status_code=400, detail=f"Node group update failed: {exc}")

    _release_mutation(slot_key)

    update = resp.get("update") or {}
    update_id = update.get("id") or ""
    if mutation_row_id:
        _update_mutation_status(
            mutation_row_id, "initiated",
            f"aws update {update_id} {update.get('status') or ''}".strip(),
        )
        try:
            with get_db().session_scope() as session:
                row = session.get(ClusterMutationRecord, mutation_row_id)
                if row is not None:
                    row.aws_update_id = update_id
        except Exception as exc:
            logger.error(f"node group mutation update-id write failed: {exc}")

    invalidate_cluster_list_cache(user_email, org_id=org_id)

    return NodeGroupUpgradeResponse(
        clusterName=cluster_name,
        nodegroupName=nodegroup_name,
        fromVersion=current,
        toVersion=target or current,
        updateId=update_id,
        status=update.get("status") or "",
        forced=bool(payload.force),
    )


class AddonDowngrade(BaseModel):
    """An installed add-on that has to move before the control plane can roll back.

    Add-ons are the one component AWS never rolls back, so a rollback leaves them
    wherever the upgrade put them. When the installed build has no counterpart
    compatible with the target, AWS's rollback-readiness insight reports ERROR and
    blocks the rollback.

    `targetVersion` is empty when no build satisfies both the target and the
    cluster's current version. That is the deadlock case: the add-on cannot be
    moved first, because the update call is checked against the version the cluster
    is on right now. The UI shows the name and the reason instead of a button.
    """

    name: str
    currentVersion: str
    targetVersion: str = ""
    # True while AWS reports the add-on is still updating (UPDATE_IN_PROGRESS /
    # UPDATING / CREATE_IN_PROGRESS / ROLLBACK_IN_PROGRESS) so the rollback panel
    # disables the button and polls until the move settles.
    inProgress: bool = False


class RollbackPlanResponse(BaseModel):
    clusterName: str
    region: str
    clusterStatus: str
    currentVersion: str
    rollbackTarget: str = ""
    eligible: bool = False
    # Why it is not eligible. The UI shows this rather than hiding the control.
    reason: str = ""
    # Node groups that must be moved down to the rollback target before the control
    # plane can move. Named `...ToReplace` for historical reasons — they used to have
    # to be replaced by new groups, which `CreateNodegroup` never allowed. See
    # `_rollback_plan_sync` for why the wire name is kept.
    nodeGroupsToReplace: List[str] = []
    # Subset of `nodeGroupsToReplace` currently rolling in AWS (UPDATING / CREATING /
    # DELETING) so the rollback panel shows in-progress state and polls rather than
    # offering a redundant button while AWS is still working.
    nodeGroupsInProgress: List[str] = []
    # Add-ons whose installed build has no counterpart for the rollback target, and
    # the build each should move to. Empty when every add-on already has one, and
    # also empty when the catalog could not be read — the latter is unknown rather
    # than clear, and AWS's own insight gates the rollback either way.
    addonsToDowngrade: List[AddonDowngrade] = []
    # True when the upgrade policy must become EXTENDED before the rollback.
    needsExtendedPolicy: bool = False
    currentPolicy: str = ""
    # Where the 7-day window was anchored, and how much to trust it. AWS publishes
    # no upgrade *completion* timestamp, so when there is no Tesserak-side record the
    # window is estimated from the update's creation time and is an upper bound: the
    # real window may be shorter. This was computed into a local variable and never
    # sent, so the caveat the design insisted on stating reached nobody.
    windowNote: str = ""


ROLLBACK_WINDOW_DAYS = 7


def _rollback_plan_sync(
    connection: Any,
    cluster_name: str,
    org_id: Optional[str] = None,
) -> RollbackPlanResponse:
    """Decide whether a rollback is possible and what it would take.

    Every check here mirrors a prerequisite AWS enforces. The point is to refuse
    early with a reason rather than to send a call AWS rejects with an error that
    does not explain itself.
    """
    region = getattr(connection, "region", None) or "us-east-1"
    eks = _pooled_boto_client("eks", connection, region=region, config=AWS_FAST_CFG)
    cluster = eks.describe_cluster(name=cluster_name)["cluster"]
    current = cluster.get("version") or ""
    status = cluster.get("status") or ""

    plan = RollbackPlanResponse(
        clusterName=cluster_name,
        region=region,
        clusterStatus=status,
        currentVersion=current,
    )

    if status != "ACTIVE":
        plan.reason = f"Cluster is {status or 'UNKNOWN'}; a rollback requires an ACTIVE cluster."
        return plan

    if not current:
        plan.reason = "The cluster reports no Kubernetes version."
        return plan

    policy = (cluster.get("upgradePolicy") or {}).get("supportType") or ""
    plan.currentPolicy = policy

    # One minor version back, and only to a version EKS still supports.
    supported = _get_eks_supported_versions_sync(connection, region, include_all=True)
    versions = [v.get("version") for v in supported.get("versions", []) if v.get("version")]
    if not versions:
        plan.reason = "The EKS version catalog could not be read."
        return plan

    below = sorted(
        [v for v in versions if parse_version(v) < parse_version(current)],
        key=lambda v: parse_version(v),
        reverse=True,
    )
    if not below:
        plan.reason = f"{current} is the lowest version EKS offers; there is nothing to roll back to."
        return plan

    # The immediate predecessor, but it must still be a version EKS supports.
    # `include_all=True` puts unsupported rows in the catalog, so membership here
    # does not by itself mean the target is usable.
    target = below[0]
    supported_now = {
        v.get("version")
        for v in supported.get("versions", [])
        if v.get("version") and str(v.get("status") or "").upper() != "UNSUPPORTED"
    }
    if target not in supported_now:
        plan.reason = (
            f"The previous version {target} is no longer supported by EKS, so it cannot be "
            f"a rollback target."
        )
        return plan

    # Held in a local until every prerequisite has passed. Assigning it here would
    # leave an ineligible plan carrying a target that looks actionable.
    rollback_target = target

    # AWS: a cluster created at its current version cannot be rolled back. Tesserak
    # cannot see creation means, so the testable proxy is whether AWS holds any
    # update record for this cluster at all.
    try:
        update_ids = eks.list_updates(name=cluster_name).get("updateIds", []) or []
    except Exception:
        update_ids = []

    recent_upgrade = None
    for uid in update_ids[:20]:
        try:
            update = eks.describe_update(name=cluster_name, updateId=uid).get("update", {})
        except Exception:
            continue
        # The EKS UpdateType enum spells an in-place version upgrade "VersionUpdate".
        # There is no "VersionUpgrade" member, so matching on that string silently
        # found no anchor and every cluster looked never-upgraded.
        if str(update.get("type") or "") != "VersionUpdate":
            continue
        recent_upgrade = update
        break

    if recent_upgrade is None and not update_ids:
        plan.reason = (
            "AWS holds no update record for this cluster, which means it was created at its "
            "current version and has never been upgraded in place. Clusters created at their "
            "current version cannot be rolled back."
        )
        return plan

    # The 7-day window runs from the upgrade COMPLETING. AWS publishes no completion
    # timestamp, so Tesserak falls back to its own record of the upgrade it performed
    # and, failing that, to the update's creation time — which is an upper bound, not
    # the real anchor. That is stated rather than hidden.
    window_note = ""
    anchor = None
    try:
        with get_db().session_scope() as session:
            # Scoped by org, account and region, not by cluster name alone. Two
            # tenants can both have a cluster called "prod", and an unscoped read
            # would let one tenant's rollback plan anchor on the other's upgrade —
            # leaking that another org upgraded this name, and wrongly opening or
            # closing the 7-day window.
            rows = (
                session.query(ClusterMutationRecord)
                .filter(ClusterMutationRecord.cluster_name == cluster_name)
                .filter(ClusterMutationRecord.mutation_type == "cluster_upgrade")
                .filter(ClusterMutationRecord.status == "initiated")
                .filter(ClusterMutationRecord.org_id == org_id)
                .filter(ClusterMutationRecord.account_id == str(getattr(connection, "accountId", None) or ""))
                .filter(ClusterMutationRecord.region == region)
                .order_by(ClusterMutationRecord.created_at.desc())
                .limit(1)
                .all()
            )
            if rows:
                anchor = rows[0].created_at
                window_note = " (from the upgrade Tesserak performed)"
    except Exception:
        anchor = None

    if anchor is None:
        created = recent_upgrade.get("createdAt") if recent_upgrade else None
        if created:
            # `createdAt` is a datetime, not an epoch number. This used to call
            # float(created), which raises TypeError on a datetime and ValueError on
            # the ISO string the API also accepts — the except swallowed it, anchor
            # stayed None, and the 7-day check below was skipped entirely. So any
            # upgrade Tesserak did not perform itself was offered as rollback-eligible
            # no matter how long ago it happened. Verified against a live update on
            # 2026-12-12: `"createdAt": "2026-12-12T18:30:23.832000+00:00"`.
            parsed = _coerce_utc_naive(created)
            if parsed is not None:
                anchor = parsed
                window_note = (
                    " (estimated from the update's creation time; AWS publishes no completion "
                    "timestamp, so the real window may be shorter)"
                )

    if anchor is not None:
        age_days = (_utcnow_naive() - anchor).total_seconds() / 86400.0
        if age_days > ROLLBACK_WINDOW_DAYS:
            plan.reason = (
                f"The last in-place upgrade was {int(age_days)} days ago. The rollback window "
                f"is {ROLLBACK_WINDOW_DAYS} days from the upgrade completing."
            )
            return plan

    # Assigned before the window check so a plan that is refused for being too old
    # still carries which anchor it was measured against.
    plan.windowNote = window_note

    # Extended-support targets need the EXTENDED policy, and flipping it is a
    # separate, consented step rather than a side effect of rolling back.
    target_entry = next(
        (v for v in supported.get("versions", []) if v.get("version") == target), {}
    )
    if str(target_entry.get("status") or "").upper() == "EXTENDED_SUPPORT" and policy != "EXTENDED":
        plan.needsExtendedPolicy = True

    # Node groups must be rolled back before the control plane moves, or kubelet ends
    # up newer than the API server. The field is still called `nodeGroupsToReplace`
    # because renaming it would falsify the historical entries in `docs/FEATURES.md`
    # and the design docs that quote the old wire name; read it as "must be rolled
    # back", which is what it has always had to be.
    #
    # This is the one read in the rollback path whose failure cannot be waved
    # through. Every other check here answers "may we roll back?"; this one answers
    # "would rolling back break the cluster?". An empty `nodeGroupsToReplace` from a
    # denied list is indistinguishable from a genuinely clean fleet, and the caller
    # gates `confirmNodeGroupsReplaced` on that list being non-empty — so swallowing
    # the error would skip the confirmation entirely and let the control plane move
    # down past node groups nobody looked at. A read that cannot be made is therefore
    # a reason the rollback is not eligible, not a reason to assume the worst case
    # is absent.
    node_groups_readable = True
    try:
        group_names = eks.list_nodegroups(clusterName=cluster_name).get("nodegroups", []) or []
    except Exception as exc:
        group_names = []
        node_groups_readable = False
        logger.warning(f"rollback: could not list node groups for {cluster_name}: {exc}")

    unreadable_groups: List[str] = []
    for ng_name in group_names:
        try:
            ng = eks.describe_nodegroup(clusterName=cluster_name, nodegroupName=ng_name)["nodegroup"]
        except Exception as exc:
            unreadable_groups.append(ng_name)
            logger.warning(f"rollback: could not read node group {ng_name} of {cluster_name}: {exc}")
            continue
        ng_version = ng.get("version") or ""
        ng_status = str(ng.get("status") or "").upper()
        if ng_version and parse_version(ng_version) > parse_version(target):
            plan.nodeGroupsToReplace.append(ng_name)
            if ng_status in {"UPDATING", "CREATING", "DELETING"}:
                plan.nodeGroupsInProgress.append(ng_name)

    if not node_groups_readable or unreadable_groups:
        plan.nodeGroupsToReplace = []
        plan.eligible = False
        plan.reason = (
            ("The node group list could not be read" if not node_groups_readable
             else "Node group(s) " + ", ".join(unreadable_groups) + " could not be read")
            + ". A rollback moves the control plane below the node groups, which would "
              "leave kubelet newer than the API server, so they have to be rolled back "
              "first. Without a complete list that ordering cannot be guaranteed, so "
              "the rollback is refused rather than assumed safe."
        )
        return plan

    # The target is known now and is useful even to a plan that is not eligible: the
    # add-on actions below name it. The rollback button is still gated on `eligible`
    # in the UI, so a plan carrying both a target and a reason does not render a
    # button beside the explanation of why it cannot be pressed.
    plan.rollbackTarget = rollback_target

    # Add-ons are the one component AWS never rolls back, so a rollback leaves them
    # wherever the upgrade put them. When the installed build has no counterpart
    # compatible with the target, AWS's rollback-readiness insight reports ERROR and
    # blocks the rollback — and Tesserak sends no `force`, which is the documented
    # bypass. Checking here tells the operator which add-on to move *before* they
    # press the button, instead of after AWS rejects the call with an error that does
    # not name the add-on.
    #
    # A candidate has to satisfy two versions at once: compatible with the target, so
    # the insight clears, and compatible with the cluster's *current* version, because
    # the add-on update endpoint validates a named version against the version the
    # cluster is on right now. `kube-proxy v1.36.0-eksbuild.71` is listed against both
    # 1.36 and 1.37 — verified 2026-12-15 — which is what makes a 1.37 -> 1.36
    # rollback possible at all. An add-on whose only target-compatible builds are
    # incompatible with the current version cannot be moved first; that is reported
    # with an empty target rather than hidden behind a generic refusal.
    try:
        addon_names = eks.list_addons(clusterName=cluster_name).get("addons", []) or []
    except Exception as exc:
        addon_names = []
        logger.warning(f"rollback: could not list add-ons for {cluster_name}: {exc}")

    for addon_name in addon_names:
        try:
            addon = eks.describe_addon(clusterName=cluster_name, addonName=addon_name)["addon"]
        except Exception as exc:
            logger.warning(f"rollback: could not read add-on {addon_name} of {cluster_name}: {exc}")
            continue
        installed = addon.get("addonVersion") or ""
        if not installed:
            continue

        # `None` means the catalog could not be read. That is unknown rather than
        # incompatible, and is not a reason to refuse: AWS re-runs its own readiness
        # insight when the rollback is initiated, so an unreadable catalog here costs
        # a warning and nothing else.
        target_compatible = _addon_versions_compatible_with(eks, addon_name, target)
        if target_compatible is None:
            continue
        if installed in target_compatible:
            continue

        current_compatible = _addon_versions_compatible_with(eks, addon_name, current) or set()
        candidates = {
            v for v in target_compatible
            if v in current_compatible and parse_version(v) < parse_version(installed)
        }
        addon_status = str(addon.get("status") or "").upper()
        addon_in_progress = addon_status in {
            "UPDATING",
            "UPDATE_IN_PROGRESS",
            "CREATE_IN_PROGRESS",
            "ROLLBACK_IN_PROGRESS",
        }
        plan.addonsToDowngrade.append(AddonDowngrade(
            name=addon_name,
            currentVersion=installed,
            # The newest build below the installed one is the shortest move that
            # clears the insight, and it keeps this helper's "newest compatible"
            # convention rather than AWS's `defaultVersion`.
            targetVersion=(max(candidates, key=parse_version) if candidates else ""),
            inProgress=addon_in_progress,
        ))

    if plan.addonsToDowngrade:
        movable = [a for a in plan.addonsToDowngrade if a.targetVersion]
        stuck = [a for a in plan.addonsToDowngrade if not a.targetVersion]
        parts = []
        if movable:
            parts.append(
                "Move " + ", ".join(f"{a.name} to {a.targetVersion}" for a in movable)
                + ", and let each settle before rolling back."
            )
        if stuck:
            parts.append(
                ", ".join(a.name for a in stuck)
                + f" has no build compatible with both {target} and the cluster's current "
                + f"{current}, so it cannot be moved first and AWS will block the rollback "
                + "until that is resolved."
            )
        plan.eligible = False
        plan.reason = (
            "Add-ons are not rolled back, and AWS blocks a rollback while an installed "
            "add-on has no build compatible with the target version. " + " ".join(parts)
        )
        return plan

    # Only now, with every AWS prerequisite checked, is the plan eligible.
    plan.eligible = True
    return plan


@app.get(
    "/clusters/{cluster_name}/rollback-plan",
    response_model=RollbackPlanResponse,
    dependencies=[Depends(require_auth_if_configured)],
)
async def get_cluster_rollback_plan(
    cluster_name: str,
    request: Request,
    account_id: Optional[str] = None,
):
    """Whether a rollback is possible, and what it takes. Always answers.

    Per the owner's decision, an ineligible cluster gets the reason rather than a
    hidden control — hiding it would make the capability invisible at the moment
    someone most needs to know why it is gone.
    """
    tenant = await resolve_tenant_context(request, allow_default_email=False)
    await _require_platform_scope(tenant, "clusters:read")
    connection = await _resolve_account_connection(tenant.user_email, account_id, org_id=tenant.org_id)
    return await asyncio.to_thread(_rollback_plan_sync, connection, cluster_name, tenant.org_id)


class ClusterRollbackRequest(BaseModel):
    """Start a control-plane rollback.

    `confirmNodeGroupsReplaced` is required and must be true. A control plane at
    the older version with node groups still newer breaks the kubelet skew rule —
    kubelet may not be newer than the API server — so those groups have to be rolled
    back first. That is a node-replacing operation the operator has to start
    deliberately, and requiring an explicit confirmation is what stops Tesserak
    starting a control-plane rollback that leaves the cluster in that state. The
    field name is historical; see `RollbackPlanResponse`.
    """

    confirmNodeGroupsReplaced: bool = False


class ClusterRollbackResponse(BaseModel):
    clusterName: str
    fromVersion: str
    toVersion: str
    updateId: str = ""
    status: str = ""
    nodeGroupsToReplace: List[str] = []


def _rollback_cluster_sync(
    connection: Any,
    cluster_name: str,
    payload: ClusterRollbackRequest,
    user_email: str,
    org_id: Optional[str],
) -> ClusterRollbackResponse:
    region = getattr(connection, "region", None) or "us-east-1"
    plan = _rollback_plan_sync(connection, cluster_name, org_id)

    if not plan.eligible:
        raise HTTPException(status_code=409, detail=plan.reason or "This cluster cannot be rolled back.")

    if plan.nodeGroupsToReplace and not payload.confirmNodeGroupsReplaced:
        raise HTTPException(
            status_code=409,
            detail=(
                f"Node group(s) {', '.join(plan.nodeGroupsToReplace)} are on a newer version "
                f"than the rollback target {plan.rollbackTarget}. Roll each one back to "
                f"{plan.rollbackTarget} and let it settle before confirming — EKS accepts "
                f"the downgrade through the node group update. Rolling the control plane "
                f"back first would leave kubelet newer than the API server."
            ),
        )

    eks = _pooled_boto_client("eks", connection, region=region, config=AWS_FAST_CFG)

    slot_key = f"{cluster_name}:rollback"
    conflict = _claim_mutation(slot_key)
    if conflict:
        raise HTTPException(status_code=409, detail=conflict)
    inflight = _inflight_update_message(eks, cluster_name)
    if inflight:
        _release_mutation(slot_key)
        raise HTTPException(status_code=409, detail=inflight)

    account_id = ""
    try:
        sts = _pooled_boto_client("sts", connection, region=region, config=AWS_FAST_CFG)
        account_id = sts.get_caller_identity().get("Account", "") or ""
    except Exception:
        pass

    mutation_row_id = _record_mutation(
        org_id=org_id,
        user_email=user_email,
        account_id=account_id,
        region=region,
        cluster_name=cluster_name,
        mutation_type="rollback",
        from_version=plan.currentVersion,
        to_version=plan.rollbackTarget,
        status="initiated",
        detail=f"nodeGroupsToReplace={','.join(plan.nodeGroupsToReplace) or 'none'}",
    )

    try:
        # `rollbackConfig` is present but empty on purpose. Its presence is what marks
        # this as a rollback rather than a plain version change; the timeout inside it
        # is optional — RollbackConfig has no required members — so leaving it out lets
        # AWS apply its own default, which is valid by definition.
        #
        # This used to send {"timeoutMinutes": 30}. That number had no basis: the design
        # recorded the sources disagreeing between 720 minutes and 7 days, and 30 matched
        # neither. Sending a value below AWS's minimum fails the whole rollback at the
        # API call, and a value above it makes a hung rollback hold the cluster longer
        # than it needs to. Neither is worth a number we cannot justify.
        resp = eks.update_cluster_version(
            name=cluster_name,
            version=plan.rollbackTarget,
            rollbackConfig={},
        )
    except Exception as exc:
        _release_mutation(slot_key)
        if mutation_row_id:
            _update_mutation_status(mutation_row_id, "failed", str(exc))
        raise HTTPException(status_code=400, detail=f"Rollback failed: {exc}")

    _release_mutation(slot_key)
    update = resp.get("update") or {}
    update_id = update.get("id") or ""
    if mutation_row_id:
        _update_mutation_status(
            mutation_row_id, "initiated",
            f"aws update {update_id} {update.get('status') or ''}".strip(),
        )
        try:
            with get_db().session_scope() as session:
                row = session.get(ClusterMutationRecord, mutation_row_id)
                if row is not None:
                    row.aws_update_id = update_id
        except Exception as exc:
            logger.error(f"rollback mutation update-id write failed: {exc}")

    invalidate_cluster_list_cache(user_email, org_id=org_id)

    return ClusterRollbackResponse(
        clusterName=cluster_name,
        fromVersion=plan.currentVersion,
        toVersion=plan.rollbackTarget,
        updateId=update_id,
        status=update.get("status") or "",
        nodeGroupsToReplace=plan.nodeGroupsToReplace,
    )


@app.post(
    "/clusters/{cluster_name}/rollback",
    response_model=ClusterRollbackResponse,
    dependencies=[Depends(require_auth_if_configured)],
)
async def rollback_cluster_version(
    cluster_name: str,
    payload: ClusterRollbackRequest,
    request: Request,
    account_id: Optional[str] = None,
):
    """Roll the control plane back one minor version.

    Same `UpdateClusterVersion` call as an upgrade, with a `rollbackConfig`. The
    guards are the plan's, re-checked at execution so a stale plan cannot start a
    rollback AWS will refuse.
    """
    tenant = await resolve_tenant_context(request, allow_default_email=False)
    await _require_platform_scope(tenant, "clusters:write")
    connection = await _resolve_account_connection(tenant.user_email, account_id, org_id=tenant.org_id)
    return await asyncio.to_thread(
        _rollback_cluster_sync,
        connection,
        cluster_name,
        payload,
        tenant.user_email,
        tenant.org_id,
    )


class AddonUpgradeRequest(BaseModel):
    """Update one EKS add-on.

    `resolveConflicts` defaults to `PRESERVE`: an add-on upgrade that silently
    overwrites a customer's configuration is a change they did not ask for and may
    not be able to undo. `OVERWRITE` is opt-in and must be named by the caller.
    """

    addonName: str
    addonVersion: Optional[str] = None
    resolveConflicts: str = "PRESERVE"


class AddonUpgradeResponse(BaseModel):
    clusterName: str
    addonName: str
    fromVersion: str
    toVersion: str
    updateId: str = ""
    status: str = ""
    resolveConflicts: str = ""


_ADDON_CONFLICT_MODES = {"OVERWRITE", "NONE", "PRESERVE"}


def _upgrade_addon_sync(
    connection: Any,
    cluster_name: str,
    payload: AddonUpgradeRequest,
    user_email: str,
    org_id: Optional[str],
) -> AddonUpgradeResponse:
    region = getattr(connection, "region", None) or "us-east-1"

    mode = (payload.resolveConflicts or "PRESERVE").strip().upper()
    if mode not in _ADDON_CONFLICT_MODES:
        raise HTTPException(
            status_code=400,
            detail=f"resolveConflicts must be one of {sorted(_ADDON_CONFLICT_MODES)}.",
        )

    addon_name = (payload.addonName or "").strip()
    if not addon_name:
        raise HTTPException(status_code=400, detail="addonName is required.")

    eks = _pooled_boto_client("eks", connection, region=region, config=AWS_FAST_CFG)

    cluster = eks.describe_cluster(name=cluster_name)["cluster"]
    if cluster.get("status") != "ACTIVE":
        raise HTTPException(
            status_code=409,
            detail=f"Cluster is {cluster.get('status') or 'UNKNOWN'}; it must be ACTIVE to update an add-on.",
        )

    try:
        addon = eks.describe_addon(clusterName=cluster_name, addonName=addon_name)["addon"]
    except Exception as exc:
        raise HTTPException(status_code=404, detail=f"Add-on {addon_name} not found: {exc}")

    from_version = addon.get("addonVersion") or ""

    # Resolve the target here rather than leaning on AWS. EKS does NOT pick the
    # newest compatible build when `addonVersion` is absent: on 2026-12-14 an
    # omitted version produced an update that returned Successful with an empty
    # error list and left kube-proxy on the version it already ran. Resolving in
    # Tesserak also makes the target the plan advertised, the version sent, and
    # the version applied one value instead of three.
    #
    # When a version IS named it is checked against the add-on's own
    # compatibility list for the cluster's Kubernetes version, because an
    # incompatible pair is rejected by EKS with an error that does not say why.
    target_version = (payload.addonVersion or "").strip()
    cluster_version = cluster.get("version") or ""

    if not target_version and cluster_version:
        newer = _newer_compatible_addon_version(eks, addon_name, from_version, cluster_version)
        if newer is False:
            raise HTTPException(
                status_code=409,
                detail=(
                    f"{addon_name} is already on the newest version compatible with "
                    f"cluster {cluster_version}; there is nothing to upgrade to."
                ),
            )
        if not isinstance(newer, str):
            # Refusing is better than sending a request known to be a no-op that
            # reports success. The caller can still name a version explicitly.
            raise HTTPException(
                status_code=502,
                detail=(
                    f"Could not determine a compatible target version for {addon_name} "
                    f"on cluster {cluster_version}, so no upgrade was sent. "
                    f"Pass addonVersion explicitly to proceed."
                ),
            )
        target_version = newer
    if target_version and cluster_version:
        try:
            available = eks.describe_addon_versions(addonName=addon_name).get("addons", [])
            compatible: set = set()
            for entry in available:
                for ver in entry.get("addonVersions", []):
                    for compat in ver.get("compatibilities", []):
                        # Compatibility.clusterVersion is the field that names the
                        # Kubernetes version this add-on version supports. There is no
                        # `compatibleAt` member, and `defaultVersion` is a Boolean that
                        # says whether this is the default *for that cluster version* —
                        # testing it truthy accepted every default version regardless of
                        # which cluster version the caller was on.
                        if compat.get("clusterVersion") == cluster_version:
                            compatible.add(ver.get("addonVersion"))
            if compatible and target_version not in compatible:
                raise HTTPException(
                    status_code=400,
                    detail=(
                        f"{addon_name} {target_version} is not compatible with cluster version "
                        f"{cluster_version}. Compatible versions include: "
                        f"{', '.join(sorted(compatible)[:6])}."
                    ),
                )
        except HTTPException:
            raise
        except Exception:
            # A compatibility lookup failure must not block the update; EKS will
            # reject an genuinely incompatible pair itself.
            pass

    account_id = ""
    try:
        sts = _pooled_boto_client("sts", connection, region=region, config=AWS_FAST_CFG)
        account_id = sts.get_caller_identity().get("Account", "") or ""
    except Exception:
        pass

    if not target_version:
        # Reached only when the cluster reported no Kubernetes version to resolve
        # against. Sending the request without a version is the silent no-op this
        # branch exists to prevent.
        raise HTTPException(
            status_code=502,
            detail=(
                f"Could not determine a target version for {addon_name}: the cluster "
                f"reported no Kubernetes version. Pass addonVersion explicitly."
            ),
        )

    slot_key = f"{cluster_name}:addon:{addon_name}"
    conflict = _claim_mutation(slot_key)
    if conflict:
        raise HTTPException(status_code=409, detail=conflict)

    mutation_row_id = _record_mutation(
        org_id=org_id,
        user_email=user_email,
        account_id=account_id,
        region=region,
        cluster_name=cluster_name,
        mutation_type="addon_upgrade",
        from_version=from_version,
        to_version=target_version,
        status="initiated",
        detail=f"resolveConflicts={mode}",
    )

    kwargs: Dict[str, Any] = {
        "clusterName": cluster_name,
        "addonName": addon_name,
        "resolveConflicts": mode,
    }
    if target_version:
        kwargs["addonVersion"] = target_version
    # Omitting `configurationValues` on `UpdateAddon` can reset custom EKS-managed
    # add-on configuration even when `resolveConflicts=PRESERVE` is passed. Carry
    # the live `configurationValues` forward explicitly on PRESERVE so customer
    # edits are never silently wiped during a version hop.
    existing_config = addon.get("configurationValues")
    if mode == "PRESERVE" and isinstance(existing_config, str) and existing_config.strip():
        kwargs["configurationValues"] = existing_config

    try:
        resp = eks.update_addon(**kwargs)
    except Exception as exc:
        _release_mutation(slot_key)
        if mutation_row_id:
            _update_mutation_status(mutation_row_id, "failed", str(exc))
        raise HTTPException(status_code=400, detail=f"Add-on update failed: {exc}")

    _release_mutation(slot_key)

    update = resp.get("update") or {}
    update_id = update.get("id") or ""
    if mutation_row_id:
        _update_mutation_status(
            mutation_row_id, "initiated",
            f"aws update {update_id} {update.get('status') or ''}".strip(),
        )
        try:
            with get_db().session_scope() as session:
                row = session.get(ClusterMutationRecord, mutation_row_id)
                if row is not None:
                    row.aws_update_id = update_id
        except Exception as exc:
            logger.error(f"addon mutation update-id write failed: {exc}")

    invalidate_cluster_list_cache(user_email, org_id=org_id)

    return AddonUpgradeResponse(
        clusterName=cluster_name,
        addonName=addon_name,
        fromVersion=from_version,
        toVersion=target_version,
        updateId=update_id,
        status=update.get("status") or "",
        resolveConflicts=mode,
    )


@app.post(
    "/clusters/{cluster_name}/addons/upgrade",
    response_model=AddonUpgradeResponse,
    dependencies=[Depends(require_auth_if_configured)],
)
async def upgrade_cluster_addon(
    cluster_name: str,
    payload: AddonUpgradeRequest,
    request: Request,
    account_id: Optional[str] = None,
):
    """Update one EKS add-on.

    Add-ons are the third step of the upgrade sequence and the only one AWS never
    rolls back — an add-on upgrade has no automatic inverse, so a rollback leaves
    add-ons where the upgrade put them. That asymmetry is deliberate and is
    surfaced in the rollback design rather than hidden.
    """
    tenant = await resolve_tenant_context(request, allow_default_email=False)
    await _require_platform_scope(tenant, "clusters:addons")
    connection = await _resolve_account_connection(tenant.user_email, account_id, org_id=tenant.org_id)
    return await asyncio.to_thread(
        _upgrade_addon_sync,
        connection,
        cluster_name,
        payload,
        tenant.user_email,
        tenant.org_id,
    )


@app.post(
    "/clusters/{cluster_name}/nodegroups/{nodegroup_name}/upgrade",
    response_model=NodeGroupUpgradeResponse,
    dependencies=[Depends(require_auth_if_configured)],
)
async def upgrade_cluster_nodegroup(
    cluster_name: str,
    nodegroup_name: str,
    payload: NodeGroupUpgradeRequest,
    request: Request,
    account_id: Optional[str] = None,
):
    """Update one managed node group's Kubernetes version.

    Node groups do not follow the control plane: AWS upgrades the control plane and
    leaves every node group where it is. This is the endpoint that closes that gap,
    and the primitive the rollback design reuses — a rollback replaces a node group
    at the older version rather than downgrading this one.
    """
    tenant = await resolve_tenant_context(request, allow_default_email=False)
    await _require_platform_scope(tenant, "clusters:nodegroups")
    connection = await _resolve_account_connection(tenant.user_email, account_id, org_id=tenant.org_id)
    return await asyncio.to_thread(
        _upgrade_nodegroup_sync,
        connection,
        cluster_name,
        nodegroup_name,
        payload,
        tenant.user_email,
        tenant.org_id,
    )


@app.patch("/clusters/{cluster_name}/nodegroups/{nodegroup_name}", dependencies=[Depends(require_auth_if_configured)])
async def update_cluster_nodegroup(
    cluster_name: str,
    nodegroup_name: str,
    payload: NodeGroupUpdateRequest,
    request: Request,
    account_id: Optional[str] = None,
):
    try:
        tenant = await resolve_tenant_context(request, allow_default_email=False)
        await _require_platform_scope(tenant, "clusters:nodegroups")
        connection = await _resolve_account_connection(tenant.user_email, account_id, org_id=tenant.org_id)

        def _update_sync():
            eks = _pooled_boto_client("eks", connection, region=connection.region or "us-east-1", config=AWS_FAST_CFG)
            current = eks.describe_nodegroup(clusterName=cluster_name, nodegroupName=nodegroup_name)["nodegroup"]
            config_kwargs = _build_nodegroup_config_update(current, payload)

            update = {}
            if config_kwargs:
                resp = eks.update_nodegroup_config(
                    clusterName=cluster_name,
                    nodegroupName=nodegroup_name,
                    **config_kwargs,
                )
                update = resp.get("update", {}) or {}

            # Tags are a separate resource API. A tag failure must not hide a successful
            # config change, so it is reported alongside rather than raised.
            tag_warning = None
            tags_applied = False
            if payload.tags is not None:
                try:
                    current_tags = current.get("tags") or {}
                    # Key presence, not value truthiness, decides what stays: filtering on
                    # `if v` would silently delete every empty-valued tag on save.
                    desired_tags = dict(payload.tags)
                    add_tags = {k: v for k, v in desired_tags.items() if current_tags.get(k) != v}
                    # eks:* keys are owned by EKS (e.g. eks:cluster-name) and must never be removed.
                    remove_keys = [k for k in current_tags if k not in desired_tags and not k.startswith("eks:")]
                    tags_applied = bool(add_tags or remove_keys)
                    if add_tags:
                        eks.tag_resource(resourceArn=current["nodegroupArn"], tags=add_tags)
                    if remove_keys:
                        eks.untag_resource(resourceArn=current["nodegroupArn"], keyNames=remove_keys)
                except Exception as tag_exc:  # noqa: BLE001
                    tag_warning = f"Node group updated, but tags were not applied: {tag_exc}"

            result = json.loads(json.dumps(update, default=str))
            result["tagWarning"] = tag_warning
            applied = sorted(config_kwargs.keys())
            # A tags-only edit still changes the node group, so it must not read as a no-op.
            if tags_applied and "tags" not in applied:
                applied.append("tags")
            result["applied"] = applied
            return result

        invalidate_cluster_list_cache(tenant.user_email, org_id=tenant.org_id)
        return await asyncio.to_thread(_update_sync)
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=400, detail=f"Node group update failed: {str(e)}")


@app.delete("/clusters/{cluster_name}/nodegroups/{nodegroup_name}", dependencies=[Depends(require_auth_if_configured)])
async def delete_cluster_nodegroup(
    cluster_name: str,
    nodegroup_name: str,
    request: Request,
    account_id: Optional[str] = None,
):
    try:
        tenant = await resolve_tenant_context(request, allow_default_email=False)
        await _require_platform_scope(tenant, "clusters:nodegroups")
        connection = await _resolve_account_connection(tenant.user_email, account_id, org_id=tenant.org_id)

        def _delete_ng_sync():
            eks = _pooled_boto_client("eks", connection, region=connection.region or "us-east-1", config=AWS_FAST_CFG)
            resp = eks.delete_nodegroup(clusterName=cluster_name, nodegroupName=nodegroup_name)
            return json.loads(json.dumps(resp.get("nodegroup", {}), default=str))

        invalidate_cluster_list_cache(tenant.user_email, org_id=tenant.org_id)
        return await asyncio.to_thread(_delete_ng_sync)
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=400, detail=f"Node group deletion failed: {str(e)}")


_K8S_RESOURCE_NAME_RE = re.compile(r"^[a-z0-9]([-a-z0-9.]*[a-z0-9])?$")


def _validate_k8s_name(value: str, label: str) -> str:
    clean = (value or "").strip()
    if not clean or len(clean) > 253 or not _K8S_RESOURCE_NAME_RE.match(clean):
        raise HTTPException(status_code=400, detail=f"Invalid Kubernetes {label}: '{value}'")
    return clean


def _kubectl_pod_action_sync(
    connection: Any,
    cluster_name: str,
    namespace: str,
    pod_name: str,
    action: str,
    force: bool = False,
    org_id: Optional[str] = None,
) -> Dict[str, Any]:
    region = connection.region or "us-east-1"
    ep_info = _get_cluster_endpoint_info(connection, region, cluster_name, org_id=org_id)
    endpoint = ep_info.get("endpoint")
    ca_data = ep_info.get("ca_data")
    if not endpoint or not ca_data:
        raise HTTPException(status_code=400, detail=f"Cluster '{cluster_name}' endpoint is not available.")

    tmpdir = tempfile.mkdtemp(prefix="tesserak_pod_")
    try:
        kc_path = Path(tmpdir) / "kubeconfig"
        kc_path.write_text(build_eks_kubeconfig_yaml(cluster_name, endpoint, ca_data, region))
        env = _pip_cli_env(build_eks_cli_env(connection, kc_path, region))
        cmd = [
            "kubectl",
            "--kubeconfig",
            str(kc_path),
            "delete",
            "pod",
            pod_name,
            "-n",
            namespace,
            "--wait=false",
        ]
        if force and action == "delete":
            cmd.extend(["--grace-period=0", "--force"])
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=20, env=env, check=False)
        out = (proc.stdout or proc.stderr or "").strip()
        if proc.returncode != 0:
            if "NotFound" in out or "not found" in out.lower():
                raise HTTPException(status_code=404, detail=f"Pod '{namespace}/{pod_name}' not found.")
            raise HTTPException(status_code=400, detail=out or f"kubectl failed while trying to {action} pod.")
        if action == "restart":
            return {
                "status": "restarting",
                "clusterName": cluster_name,
                "namespace": namespace,
                "podName": pod_name,
                "message": f'Pod "{pod_name}" in namespace "{namespace}" restart triggered (controller will recreate a fresh pod).',
            }
        return {
            "status": "deleting",
            "clusterName": cluster_name,
            "namespace": namespace,
            "podName": pod_name,
            "message": f'Pod "{pod_name}" in namespace "{namespace}" deletion requested.',
        }
    except subprocess.TimeoutExpired:
        raise HTTPException(status_code=504, detail=f"Timed out waiting for kubectl to {action} pod '{namespace}/{pod_name}'.")
    except FileNotFoundError:
        raise HTTPException(status_code=500, detail="kubectl CLI is not installed on the backend host.")
    finally:
        shutil.rmtree(tmpdir, ignore_errors=True)


@app.post("/clusters/{cluster_name}/pods/{namespace}/{pod_name}/restart", dependencies=[Depends(require_auth_if_configured)])
async def restart_cluster_pod(
    cluster_name: str,
    namespace: str,
    pod_name: str,
    request: Request,
    account_id: Optional[str] = None,
):
    tenant = await resolve_tenant_context(request, allow_default_email=False)
    clean_ns = _validate_k8s_name(namespace, "namespace")
    clean_pod = _validate_k8s_name(pod_name, "pod name")
    eff = await _require_platform_scope(tenant, "clusters:write")
    require_k8s_permission(eff, cluster_name, clean_ns, "pods", "delete")
    connection = await _resolve_account_connection(tenant.user_email, account_id, org_id=tenant.org_id)
    return await asyncio.to_thread(_kubectl_pod_action_sync, connection, cluster_name, clean_ns, clean_pod, "restart", False, tenant.org_id)


@app.delete("/clusters/{cluster_name}/pods/{namespace}/{pod_name}", dependencies=[Depends(require_auth_if_configured)])
async def delete_cluster_pod(
    cluster_name: str,
    namespace: str,
    pod_name: str,
    request: Request,
    force: bool = False,
    account_id: Optional[str] = None,
):
    tenant = await resolve_tenant_context(request, allow_default_email=False)
    clean_ns = _validate_k8s_name(namespace, "namespace")
    clean_pod = _validate_k8s_name(pod_name, "pod name")
    eff = await _require_platform_scope(tenant, "clusters:write")
    require_k8s_permission(eff, cluster_name, clean_ns, "pods", "delete")
    connection = await _resolve_account_connection(tenant.user_email, account_id, org_id=tenant.org_id)
    return await asyncio.to_thread(_kubectl_pod_action_sync, connection, cluster_name, clean_ns, clean_pod, "delete", force, tenant.org_id)


def _format_k8s_event_item(ev: Dict[str, Any]) -> Dict[str, Any]:
    meta = ev.get("metadata") or {}
    src = ev.get("source") or {}
    involved = ev.get("involvedObject") or {}
    last_ts = ev.get("lastTimestamp") or ev.get("eventTime") or meta.get("creationTimestamp")
    first_ts = ev.get("firstTimestamp") or ev.get("eventTime") or meta.get("creationTimestamp")
    source_name = src.get("component") or ev.get("reportingComponent") or ""
    if src.get("host"):
        source_name = f"{source_name} ({src['host']})" if source_name else src["host"]
    return {
        "type": ev.get("type") or "Normal",
        "reason": ev.get("reason") or "Event",
        "message": ev.get("message") or "",
        "count": int(ev.get("count") or 1),
        "source": source_name or "kubernetes",
        "involvedKind": involved.get("kind") or "",
        "involvedName": involved.get("name") or "",
        "firstSeen": first_ts,
        "lastSeen": last_ts,
    }


def _fetch_pod_events_sync(
    connection: Any,
    cluster_name: str,
    namespace: str,
    pod_name: str,
) -> Dict[str, Any]:
    region = connection.region or "us-east-1"
    eks = _pooled_boto_client("eks", connection, region=region, config=AWS_FAST_CFG)
    cluster_info = eks.describe_cluster(name=cluster_name).get("cluster", {})
    endpoint = cluster_info.get("endpoint")
    ca_data = (cluster_info.get("certificateAuthority") or {}).get("data")
    if not endpoint or not ca_data:
        return {"events": [], "pod": None, "warning": f"Cluster '{cluster_name}' endpoint not ready"}

    tmpdir = tempfile.mkdtemp(prefix="tesserak_pe_")
    try:
        kc_path = Path(tmpdir) / "kubeconfig"
        kc_path.write_text(build_eks_kubeconfig_yaml(cluster_name, endpoint, ca_data, region))
        env = _pip_cli_env(build_eks_cli_env(connection, kc_path, region))
        ev_proc = subprocess.run(
            [
                "kubectl",
                "--kubeconfig",
                str(kc_path),
                "get",
                "events",
                "-n",
                namespace,
                "--field-selector",
                f"involvedObject.name={pod_name},involvedObject.kind=Pod",
                "-o",
                "json",
            ],
            capture_output=True,
            text=True,
            timeout=15,
            env=env,
            check=False,
        )
        events: List[Dict[str, Any]] = []
        warning: Optional[str] = None
        if ev_proc.returncode == 0:
            raw_items = (json.loads(ev_proc.stdout or "{}").get("items")) or []
            events = [_format_k8s_event_item(it) for it in raw_items]
            events.sort(key=lambda e: str(e.get("lastSeen") or ""), reverse=True)
        else:
            err = (ev_proc.stderr or ev_proc.stdout or "").strip().splitlines()
            warning = err[-1] if err else "Unable to query pod events"

        pod_summary: Optional[Dict[str, Any]] = None
        pod_proc = subprocess.run(
            ["kubectl", "--kubeconfig", str(kc_path), "get", "pod", pod_name, "-n", namespace, "-o", "json"],
            capture_output=True,
            text=True,
            timeout=15,
            env=env,
            check=False,
        )
        if pod_proc.returncode == 0 and pod_proc.stdout.strip():
            pod_summary = _extract_pod_summary(json.loads(pod_proc.stdout))

        return {"events": events, "pod": pod_summary, "warning": warning}
    except subprocess.TimeoutExpired:
        return {"events": [], "pod": None, "warning": "Timed out fetching pod events"}
    except FileNotFoundError:
        return {"events": [], "pod": None, "warning": "kubectl CLI not installed"}
    finally:
        shutil.rmtree(tmpdir, ignore_errors=True)


@app.get("/clusters/{cluster_name}/pods/{namespace}/{pod_name}/events", dependencies=[Depends(require_auth_if_configured)])
async def get_cluster_pod_events(
    cluster_name: str,
    namespace: str,
    pod_name: str,
    request: Request,
    account_id: Optional[str] = None,
):
    tenant = await resolve_tenant_context(request, allow_default_email=False)
    clean_ns = _validate_k8s_name(namespace, "namespace")
    clean_pod = _validate_k8s_name(pod_name, "pod name")
    eff = await _require_platform_scope(tenant, "clusters:read")
    require_k8s_permission(eff, cluster_name, clean_ns, "events", "view")
    connection = await _resolve_account_connection(tenant.user_email, account_id, org_id=tenant.org_id)
    return await asyncio.to_thread(_fetch_pod_events_sync, connection, cluster_name, clean_ns, clean_pod)


@app.delete("/clusters/{cluster_name}", dependencies=[Depends(require_auth_if_configured)])
async def delete_cluster(
    cluster_name: str,
    request: Request,
    account_id: Optional[str] = None,
):
    tenant: Optional[TenantContext] = None
    try:
        tenant = await resolve_tenant_context(request, allow_default_email=False)
        await _require_platform_scope(tenant, "clusters:write")
        eks_client = await connection_manager.get_aws_client(
            tenant.user_email, account_id=account_id, org_id=tenant.org_id
        )
        if not eks_client:
            raise HTTPException(
                status_code=400,
                detail=f"No valid AWS connection found{' for account ' + account_id if account_id else ''}. Please add AWS credentials in Integrations.",
            )

        # Get current state before deletion
        current_state = state_manager.get_cluster_state(
            tenant.user_email, cluster_name, org_id=tenant.org_id
        )
        updated_state = None
        if current_state:
            updated_state = state_data.record_state_change(
                current_state,
                "delete_initiated",
                {"timestamp": _utcnow_naive().isoformat()}
            )
            state_manager.save_cluster_state(
                tenant.user_email, cluster_name, updated_state, org_id=tenant.org_id
            )
        
        # Delete from AWS
        await asyncio.to_thread(eks_client.delete_cluster, name=cluster_name)
        invalidate_cluster_list_cache(tenant.user_email, org_id=tenant.org_id)
        
        if current_state and updated_state:
            final_state = state_data.record_state_change(
                updated_state,
                "deleted",
                {"timestamp": _utcnow_naive().isoformat(), "status": "DELETING"}
            )
            final_state["deleteInitiatedBy"] = "tesserak"
            state_manager.save_cluster_state(
                tenant.user_email, cluster_name, final_state, org_id=tenant.org_id
            )
        
        return {"message": f"Cluster {cluster_name} deletion initiated"}
    except HTTPException:
        raise
    except Exception as e:
        if tenant is not None and 'current_state' in locals() and current_state and 'updated_state' in locals() and updated_state:
            failed_state = state_data.record_state_change(
                updated_state,
                "delete_failed",
                {"error": str(e)}
            )
            state_manager.save_cluster_state(
                tenant.user_email, cluster_name, failed_state, org_id=tenant.org_id
            )
        raise HTTPException(status_code=500, detail=str(e))


@app.post("/clusters/{cluster_name}/sync", dependencies=[Depends(require_auth_if_configured)])
async def sync_cluster_state(
    cluster_name: str,
    request: Request,
    account_id: Optional[str] = None,
):
    try:
        tenant = await resolve_tenant_context(request, allow_default_email=False)
        await _require_platform_scope(tenant, "clusters:sync")
        connection = await _resolve_account_connection(tenant.user_email, account_id, org_id=tenant.org_id)
        region = connection.region or "us-east-1"

        def _sync_pull():
            eks_client = _pooled_boto_client("eks", connection, region=region, config=AWS_FAST_CFG)
            cluster_info = eks_client.describe_cluster(name=cluster_name)["cluster"]
            try:
                ng_names = eks_client.list_nodegroups(clusterName=cluster_name).get("nodegroups", [])
                nodegroups = [
                    eks_client.describe_nodegroup(clusterName=cluster_name, nodegroupName=n)["nodegroup"]
                    for n in ng_names[:20]
                ]
            except Exception:
                nodegroups = []
            aws_state = json.loads(
                json.dumps(
                    {
                        "status": cluster_info["status"],
                        "endpoint": cluster_info.get("endpoint"),
                        "version": cluster_info.get("version"),
                        "nodeGroups": nodegroups,
                        "aws_response": cluster_info,
                    },
                    default=str,
                )
            )
            current_wrapper = state_manager.get_cluster_state(
                tenant.user_email, cluster_name, org_id=tenant.org_id
            )
            base_state = (
                dict(current_wrapper.get("state", current_wrapper))
                if current_wrapper
                else {"name": cluster_name, "region": cluster_info["arn"].split(":")[3]}
            )
            change_type = "sync" if current_wrapper else "initial_sync"
            updated_state = state_data.record_state_change(
                base_state,
                change_type,
                {"aws_state": aws_state},
            )
            state_manager.save_cluster_state(
                tenant.user_email, cluster_name, updated_state, org_id=tenant.org_id
            )
            return {
                "message": "State synchronized successfully",
                "status": aws_state["status"],
                "version": aws_state["version"],
                "nodeGroupsCount": len(nodegroups),
            }

        res = await asyncio.to_thread(_sync_pull)
        invalidate_cluster_list_cache(tenant.user_email, org_id=tenant.org_id)
        return res
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


def _community_addon_namespace(addon_id: str) -> str:
    """Namespace a community addon installs into.

    Mirrors the resolution in `_install_community_addon_sync` so the authorization
    gate and the helm sink can never disagree about the target namespace.
    """
    cfg = _COMMUNITY_ADDON_REPOS.get(addon_id, {})
    return str(cfg.get("namespace") or "kube-system")


@app.post("/clusters/{cluster_name}/community-addons", dependencies=[Depends(require_auth_if_configured)])
async def install_cluster_community_addon(
    cluster_name: str,
    payload: CommunityAddonInstallRequest,
    request: Request,
    account_id: Optional[str] = None,
):
    tenant = await resolve_tenant_context(request, allow_default_email=False)
    eff = await _require_platform_scope(tenant, "clusters:addons")
    addon_id = payload.addonId.strip()
    # `helm upgrade --install` runs with the org connector's cluster authority, not the
    # caller's k8s identity, so the caller must also hold the matching k8s permission in
    # the addon's target namespace (deny-first engine, as the sibling pod routes do).
    # Both edit and delete are gated because `_clear_stuck_helm_release` can `helm
    # uninstall` a pending-install release or `helm rollback 0` a pending-upgrade one on
    # the same code path.
    target_ns = _community_addon_namespace(addon_id)
    require_k8s_permission(eff, cluster_name, target_ns, "deployments", "edit")
    require_k8s_permission(eff, cluster_name, target_ns, "deployments", "delete")
    connection = await _resolve_account_connection(tenant.user_email, account_id, org_id=tenant.org_id)
    region = connection.region or "us-east-1"
    addon = AddonModel(
        id=payload.addonId.strip(),
        name=payload.name or payload.addonId.strip(),
        type="community",
        version=payload.version,
        valuesYaml=payload.valuesYaml,
    )
    res = await install_community_addon(connection, region, cluster_name, addon)

    def _record_result():
        wrapper = state_manager.get_cluster_state(tenant.user_email, cluster_name, org_id=tenant.org_id)
        if not wrapper:
            return
        base = dict(wrapper.get("state", wrapper))
        existing = [r for r in (base.get("communityAddons") or []) if isinstance(r, dict) and r.get("id") != res.get("id")]
        existing.append(res)
        updated = state_data.record_state_change(
            base,
            "community_addon_install",
            {"communityAddons": existing, "addon": res},
        )
        state_manager.save_cluster_state(tenant.user_email, cluster_name, updated, org_id=tenant.org_id)

    await asyncio.to_thread(_record_result)
    _invalidate_addon_details_cache(
        user_email=tenant.user_email,
        cluster_name=cluster_name,
        addon_id=addon.id,
        org_id=tenant.org_id,
    )
    if res.get("status") in ("failed", "unsupported"):
        raise HTTPException(status_code=400, detail=res.get("details") or f"Failed to install {addon.id}")
    return res


def _latest_addon_history_entry(state_dict: Dict[str, Any], addon_id: str) -> Dict[str, str]:
    target = (addon_id or "").lower()
    for entry in reversed(state_dict.get("history") or []):
        if not isinstance(entry, dict):
            continue
        etype = entry.get("type")
        details = entry.get("details") if isinstance(entry.get("details"), dict) else {}
        if etype == "community_addon_uninstall" and str(details.get("addonId") or "").lower() == target:
            return {
                "logs": str(details.get("logs") or ""),
                "details": str(details.get("details") or ""),
                "timestamp": str(entry.get("timestamp") or ""),
            }
        if etype == "community_addon_install":
            addon_obj = details.get("addon") if isinstance(details.get("addon"), dict) else {}
            if str(addon_obj.get("id") or "").lower() == target:
                return {
                    "logs": str(addon_obj.get("logs") or ""),
                    "details": str(addon_obj.get("details") or ""),
                    "timestamp": str(entry.get("timestamp") or ""),
                }
    return {"logs": "", "details": "", "timestamp": ""}


_ADDON_RESOURCE_ALIASES: Dict[str, List[str]] = {
    "argo-cd": ["argocd", "argo-cd"],
    "argo-workflow": ["argo-workflows", "argo-server", "workflow-controller"],
    "argo-workflows": ["argo-workflows", "argo-server", "workflow-controller"],
    "aws-load-balancer-controller": ["aws-load-balancer-controller", "aws-load-balancer-webhook"],
    "grafana-stack": ["grafana-stack", "kube-prometheus-stack", "grafana", "prometheus", "alertmanager"],
}


def _endpoint_cache_scope(connection: Any, org_id: Optional[str] = None) -> str:
    parts = [
        str(getattr(connection, "id", None) or "").strip(),
        str(getattr(connection, "authMethod", None) or "").strip(),
        str(getattr(connection, "roleArn", None) or "").strip(),
        str(getattr(connection, "accessKey", None) or "").strip(),
        str(getattr(connection, "accountId", None) or "").strip(),
    ]
    conn_scope = "|".join(parts) if any(parts) else "default"
    clean_org = (org_id or "").strip()
    return f"{clean_org}:{conn_scope}" if clean_org else conn_scope


def _cache_cluster_endpoint_info(
    connection: Any,
    region: str,
    cluster_name: str,
    cluster_info: Dict[str, Any],
    org_id: Optional[str] = None,
) -> None:
    endpoint = cluster_info.get("endpoint")
    ca_data = (cluster_info.get("certificateAuthority") or {}).get("data")
    status = cluster_info.get("status")
    if endpoint and ca_data and status == "ACTIVE":
        scope = _endpoint_cache_scope(connection, org_id=org_id)
        cache_key = f"cluster_ep:{scope}:{region}:{cluster_name}"
        _EKS_META_CACHE[cache_key] = (
            time.monotonic() + 90.0,
            {"endpoint": endpoint, "ca_data": ca_data, "status": status},
        )


def _get_cluster_endpoint_info(
    connection: Any,
    region: str,
    cluster_name: str,
    org_id: Optional[str] = None,
) -> Dict[str, Any]:
    scope = _endpoint_cache_scope(connection, org_id=org_id)
    cache_key = f"cluster_ep:{scope}:{region}:{cluster_name}"
    cached = _EKS_META_CACHE.get(cache_key)
    if cached and cached[0] > time.monotonic():
        return cached[1]
    eks = _pooled_boto_client("eks", connection, region=region, config=AWS_FAST_CFG)
    cluster_info = eks.describe_cluster(name=cluster_name).get("cluster", {})
    _cache_cluster_endpoint_info(connection, region, cluster_name, cluster_info, org_id=org_id)
    return {
        "endpoint": cluster_info.get("endpoint"),
        "ca_data": (cluster_info.get("certificateAuthority") or {}).get("data"),
        "status": cluster_info.get("status"),
    }


def _invalidate_addon_details_cache(
    user_email: str,
    cluster_name: str,
    addon_id: str,
    org_id: Optional[str] = None,
) -> None:
    scopes = [s for s in (org_id, (user_email or "").strip().lower()) if s]
    for scope in scopes:
        prefix = f"addon_details:{scope}:{cluster_name}:{addon_id.lower()}:"
        for key in list(_EKS_META_CACHE.keys()):
            if key.startswith(prefix):
                _EKS_META_CACHE.pop(key, None)


def _build_addon_release_tokens(
    addon_id: str,
    release: str,
    chart: Optional[str] = None,
) -> Tuple[set, set]:
    exact: set = set()
    stems: set = set()
    for raw in (addon_id, release, chart or ""):
        val = str(raw or "").strip().lower()
        if not val:
            continue
        exact.add(val)
        chart_base = _strip_chart_version_suffix(val)
        if chart_base:
            exact.add(chart_base)
            stems.add(chart_base)
    for key in list(exact):
        for alias in _ADDON_RESOURCE_ALIASES.get(key, []):
            exact.add(alias)
            stems.add(alias)
    if any(t.endswith("-controller") for t in exact):
        for t in list(exact):
            if t.endswith("-controller"):
                stem = t[: -len("-controller")]
                if len(stem) >= 4:
                    stems.add(f"{stem}-webhook")
    stems.update(exact)
    return {t for t in exact if len(t) >= 2}, {t for t in stems if len(t) >= 2}


def _matches_prefix_or_exact(candidate: str, tokens: set) -> bool:
    c = (candidate or "").strip().lower()
    if not c:
        return False
    return any(c == tok or c.startswith(f"{tok}-") for tok in tokens)


def _k8s_item_matches_release(item: Dict[str, Any], exact_tokens: set, stem_tokens: set) -> bool:
    meta = item.get("metadata") or {}
    labels = {str(k).lower(): str(v).lower() for k, v in (meta.get("labels") or {}).items()}
    annotations = {str(k).lower(): str(v).lower() for k, v in (meta.get("annotations") or {}).items()}
    name = str(meta.get("name") or "").lower()
    owners = [str(ref.get("name") or "").lower() for ref in (meta.get("ownerReferences") or []) if ref.get("name")]

    helm_rel = annotations.get("meta.helm.sh/release-name", "").strip()
    if helm_rel:
        return helm_rel in exact_tokens

    app_inst = labels.get("app.kubernetes.io/instance", "").strip()
    if app_inst:
        return app_inst in exact_tokens

    lbl_rel = labels.get("release", "").strip()
    if lbl_rel:
        return lbl_rel in exact_tokens

    helm_chart = labels.get("helm.sh/chart", "").strip()
    if helm_chart:
        chart_base = _strip_chart_version_suffix(helm_chart)
        return _matches_prefix_or_exact(chart_base, stem_tokens)

    for lbl_key in ("app.kubernetes.io/name", "app.kubernetes.io/part-of", "app", "k8s-app"):
        val = labels.get(lbl_key, "").strip()
        if val and _matches_prefix_or_exact(val, stem_tokens):
            return True

    if _matches_prefix_or_exact(name, stem_tokens):
        return True

    return any(_matches_prefix_or_exact(owner, stem_tokens) for owner in owners)


def _k8s_event_matches_release(ev: Dict[str, Any], stem_tokens: set, matched_names: set) -> bool:
    involved = str(((ev.get("involvedObject") or {}).get("name")) or "").strip().lower()
    if not involved:
        return False
    if involved in matched_names:
        return True
    return _matches_prefix_or_exact(involved, stem_tokens)


def _resolve_community_addon_target(
    user_email: str,
    cluster_name: str,
    addon_id: str,
    namespace_override: Optional[str] = None,
    release_override: Optional[str] = None,
    org_id: Optional[str] = None,
) -> Tuple[str, str, Dict[str, Any], Dict[str, Any], Dict[str, Any], Dict[str, Any]]:
    cfg = _COMMUNITY_ADDON_REPOS.get(addon_id, {})
    preset = _COMMUNITY_ADDON_PRESETS.get(addon_id, {})
    release = str(cfg.get("release") or addon_id)
    namespace = str(cfg.get("namespace") or "kube-system")

    wrapper = (
        state_manager.get_cluster_state(user_email, cluster_name, org_id=org_id)
        if org_id is not None
        else state_manager.get_cluster_state(user_email, cluster_name)
    )
    base_state = dict(wrapper.get("state", wrapper)) if wrapper else {}
    tracked = next(
        (
            r for r in (base_state.get("communityAddons") or [])
            if isinstance(r, dict) and str(r.get("id") or "").lower() == addon_id.lower()
        ),
        {},
    )
    if tracked.get("releaseName"):
        release = str(tracked["releaseName"])
    if tracked.get("namespace"):
        namespace = str(tracked["namespace"])
    if release_override:
        release = str(release_override).strip()
    if namespace_override:
        namespace = str(namespace_override).strip()
    return release, namespace, cfg, preset, tracked, base_state


def _fetch_community_addon_details_sync(
    connection: Any,
    user_email: str,
    cluster_name: str,
    addon_id: str,
    namespace_override: Optional[str] = None,
    release_override: Optional[str] = None,
    refresh: bool = False,
    org_id: Optional[str] = None,
) -> Dict[str, Any]:
    region = connection.region or "us-east-1"
    release, namespace, cfg, preset, tracked, base_state = _resolve_community_addon_target(
        user_email,
        cluster_name,
        addon_id,
        namespace_override=namespace_override,
        release_override=release_override,
        org_id=org_id,
    )
    cache_scope = org_id or (user_email or "").strip().lower()
    details_cache_key = f"addon_details:{cache_scope}:{cluster_name}:{addon_id.lower()}:{namespace}:{release}"
    if not refresh:
        cached_details = _EKS_META_CACHE.get(details_cache_key)
        if cached_details and cached_details[0] > time.monotonic():
            return cached_details[1]

    ep_info = _get_cluster_endpoint_info(connection, region, cluster_name, org_id=org_id)
    endpoint = ep_info.get("endpoint")
    ca_data = ep_info.get("ca_data")

    helm_status: Optional[Dict[str, Any]] = None
    notes = tracked.get("notes") or ""
    values_yaml = tracked.get("valuesYaml") or ""
    pods: List[Dict[str, Any]] = []
    services: List[Dict[str, Any]] = []
    ingresses: List[Dict[str, Any]] = []
    events: List[Dict[str, Any]] = []

    exact_tokens, stem_tokens = _build_addon_release_tokens(
        addon_id,
        release,
        chart=str(tracked.get("chart") or cfg.get("chart") or ""),
    )

    if endpoint and ca_data and ep_info.get("status") == "ACTIVE":
        tmpdir = tempfile.mkdtemp(prefix="tesserak_cad_")
        try:
            tmp_path = Path(tmpdir)
            kc_path = tmp_path / "kubeconfig"
            kc_path.write_text(build_eks_kubeconfig_yaml(cluster_name, endpoint, ca_data, region))
            helm_bin = _resolve_helm_binary()

            def _run_helm_status() -> Optional[Dict[str, Any]]:
                if not helm_bin:
                    return None
                env_st = _isolated_helm_env(connection, kc_path, region, tmp_path / "st")
                st_p = subprocess.run(
                    [helm_bin, "status", release, "-n", namespace, "-o", "json", "--kubeconfig", str(kc_path)],
                    capture_output=True,
                    text=True,
                    timeout=15,
                    env=env_st,
                    check=False,
                )
                if st_p.returncode == 0 and st_p.stdout.strip():
                    return json.loads(st_p.stdout)
                return None

            def _run_helm_values() -> str:
                if not helm_bin:
                    return ""
                env_val = _isolated_helm_env(connection, kc_path, region, tmp_path / "val")
                val_p = subprocess.run(
                    [helm_bin, "get", "values", release, "-n", namespace, "-o", "yaml", "--kubeconfig", str(kc_path)],
                    capture_output=True,
                    text=True,
                    timeout=15,
                    env=env_val,
                    check=False,
                )
                if val_p.returncode != 0:
                    return ""
                lines = [
                    ln for ln in (val_p.stdout or "").splitlines()
                    if ln.strip() != "USER-SUPPLIED VALUES:"
                ]
                cleaned = "\n".join(lines).strip()
                if cleaned and cleaned.lower() not in ("null", "{}"):
                    return cleaned
                return ""

            def _run_kubectl_resources() -> List[Dict[str, Any]]:
                env_k8s = _isolated_helm_env(connection, kc_path, region, tmp_path / "k8s")
                res_p = subprocess.run(
                    [
                        "kubectl",
                        "--kubeconfig",
                        str(kc_path),
                        "get",
                        "pods,svc,ingress,events",
                        "-n",
                        namespace,
                        "-o",
                        "json",
                    ],
                    capture_output=True,
                    text=True,
                    timeout=15,
                    env=env_k8s,
                    check=False,
                )
                if res_p.returncode == 0 and res_p.stdout.strip():
                    return (json.loads(res_p.stdout) or {}).get("items") or []
                return []

            with ThreadPoolExecutor(max_workers=3) as pool:
                f_st = pool.submit(_run_helm_status)
                f_val = pool.submit(_run_helm_values)
                f_k8s = pool.submit(_run_kubectl_resources)

                helm_status = f_st.result()
                fetched_val = f_val.result()
                items = f_k8s.result()

            info_notes = ((helm_status or {}).get("info") or {}).get("notes")
            if info_notes and not notes:
                notes = info_notes
            if fetched_val:
                values_yaml = fetched_val

            matched_obj_names: set = set()
            raw_events: List[Dict[str, Any]] = []
            for it in items:
                kind = it.get("kind")
                if kind == "Event":
                    raw_events.append(it)
                    continue
                if not _k8s_item_matches_release(it, exact_tokens, stem_tokens):
                    continue
                meta = it.get("metadata") or {}
                obj_name = str(meta.get("name") or "").lower()
                if obj_name:
                    matched_obj_names.add(obj_name)
                if kind == "Pod":
                    pods.append(_extract_pod_summary(it))
                elif kind == "Service":
                    spec = it.get("spec") or {}
                    status = it.get("status") or {}
                    lb_ing = ((status.get("loadBalancer") or {}).get("ingress")) or []
                    external_hosts = [
                        x.get("hostname") or x.get("ip")
                        for x in lb_ing
                        if x.get("hostname") or x.get("ip")
                    ]
                    services.append({
                        "name": meta.get("name"),
                        "type": spec.get("type"),
                        "clusterIP": spec.get("clusterIP"),
                        "externalEndpoints": external_hosts,
                        "ports": [
                            f"{p.get('port')}/{p.get('protocol', 'TCP')}"
                            + (f" -> {p.get('nodePort')}" if p.get("nodePort") else "")
                            for p in (spec.get("ports") or [])
                        ],
                    })
                elif kind == "Ingress":
                    spec = it.get("spec") or {}
                    status = it.get("status") or {}
                    hosts = [r.get("host") for r in (spec.get("rules") or []) if r.get("host")]
                    lb_ing = ((status.get("loadBalancer") or {}).get("ingress")) or []
                    addresses = [x.get("hostname") or x.get("ip") for x in lb_ing if x.get("hostname") or x.get("ip")]
                    ingresses.append({
                        "name": meta.get("name"),
                        "className": spec.get("ingressClassName"),
                        "hosts": hosts,
                        "addresses": addresses,
                        "tls": bool(spec.get("tls")),
                    })

            for ev_raw in raw_events:
                if _k8s_event_matches_release(ev_raw, stem_tokens, matched_obj_names):
                    events.append(_format_k8s_event_item(ev_raw))
            events.sort(key=lambda e: str(e.get("lastSeen") or ""), reverse=True)
        except Exception as exc:
            logger.warning(f"Community addon live inspection warning for {addon_id}: {exc}")
        finally:
            shutil.rmtree(tmpdir, ignore_errors=True)

    hist_entry = _latest_addon_history_entry(base_state, addon_id)
    payload = {
        "id": addon_id,
        "releaseName": release,
        "namespace": namespace,
        "helmStatus": (helm_status or {}).get("info") or {},
        "notes": notes,
        "valuesYaml": values_yaml,
        "presetValuesYaml": preset.get("presetValuesYaml") or "",
        "accessHints": preset.get("accessHints") or [],
        "logs": tracked.get("logs") or hist_entry.get("logs") or "",
        "details": tracked.get("details") or hist_entry.get("details") or "",
        "updatedAt": tracked.get("updatedAt") or hist_entry.get("timestamp") or None,
        "resources": {
            "pods": pods,
            "services": services,
            "ingresses": ingresses,
        },
        "events": events[:50],
    }
    _EKS_META_CACHE[details_cache_key] = (time.monotonic() + 30.0, payload)
    return payload


@app.get("/clusters/{cluster_name}/community-addons/{addon_id}/details", dependencies=[Depends(require_auth_if_configured)])
async def get_cluster_community_addon_details(
    cluster_name: str,
    addon_id: str,
    request: Request,
    account_id: Optional[str] = None,
    namespace: Optional[str] = None,
    release_name: Optional[str] = None,
    refresh: bool = False,
):
    tenant = await resolve_tenant_context(request, allow_default_email=False)
    eff = await _require_platform_scope(tenant, "clusters:read")
    clean_ns = _validate_k8s_name(namespace, "namespace") if namespace else None
    clean_release = _validate_k8s_name(release_name, "release name") if release_name else None
    # Resolve the target exactly as `_fetch_community_addon_details_sync` does, so the
    # caller-supplied namespace/release overrides are gated on the namespace actually read.
    _release, target_ns, _cfg, _preset, _tracked, _base = _resolve_community_addon_target(
        tenant.user_email,
        cluster_name,
        addon_id,
        namespace_override=clean_ns,
        release_override=clean_release,
        org_id=tenant.org_id,
    )
    # `helm get values` / `helm status` read the release's stored sh.helm.release.v1.*
    # Secret and return the values unredacted, so secrets access is required as well as
    # pod/event reads — can_k8s_permission does no resource subsumption.
    require_k8s_permission(eff, cluster_name, target_ns, "pods", "view")
    require_k8s_permission(eff, cluster_name, target_ns, "secrets", "view")
    connection = await _resolve_account_connection(tenant.user_email, account_id, org_id=tenant.org_id)
    return await asyncio.to_thread(
        _fetch_community_addon_details_sync,
        connection,
        tenant.user_email,
        cluster_name,
        addon_id,
        clean_ns,
        clean_release,
        refresh,
        tenant.org_id,
    )


def _uninstall_community_addon_sync(
    connection: Any,
    user_email: str,
    cluster_name: str,
    addon_id: str,
    org_id: Optional[str] = None,
) -> Dict[str, Any]:
    region = connection.region or "us-east-1"
    release, namespace, _cfg, _preset, _tracked, _base_state = _resolve_community_addon_target(
        user_email, cluster_name, addon_id, org_id=org_id
    )
    helm_bin = _resolve_helm_binary()
    if not helm_bin:
        raise HTTPException(status_code=500, detail="Helm CLI is not installed on the backend host.")

    ep_info = _get_cluster_endpoint_info(connection, region, cluster_name, org_id=org_id)
    endpoint = ep_info.get("endpoint")
    ca_data = ep_info.get("ca_data")
    if not endpoint or not ca_data:
        raise HTTPException(status_code=400, detail=f"Cluster '{cluster_name}' endpoint is not available.")

    with _get_helm_lock(cluster_name, release):
        tmpdir = tempfile.mkdtemp(prefix="tesserak_hu_")
        try:
            tmp_path = Path(tmpdir)
            kc_path = tmp_path / "kubeconfig"
            kc_path.write_text(build_eks_kubeconfig_yaml(cluster_name, endpoint, ca_data, region))
            env = _isolated_helm_env(connection, kc_path, region, tmp_path)
            proc = subprocess.run(
                [helm_bin, "uninstall", release, "-n", namespace, "--kubeconfig", str(kc_path)],
                capture_output=True,
                text=True,
                timeout=60,
                env=env,
                check=False,
            )
            combined_out = "\n".join(
                part for part in [(proc.stdout or "").strip(), (proc.stderr or "").strip()] if part
            ).strip()
            trace_log = f"$ helm uninstall {release} -n {namespace}\n{combined_out or 'release uninstalled'}"
            if proc.returncode != 0 and "not found" not in combined_out.lower():
                raise HTTPException(status_code=400, detail=combined_out or f"Failed to uninstall {release}")
        finally:
            shutil.rmtree(tmpdir, ignore_errors=True)

    details_msg = combined_out or f'Uninstalled Helm release "{release}" from namespace "{namespace}".'
    wrapper = (
        state_manager.get_cluster_state(user_email, cluster_name, org_id=org_id)
        if org_id is not None
        else state_manager.get_cluster_state(user_email, cluster_name)
    )
    if wrapper:
        base = dict(wrapper.get("state", wrapper))
        remaining_comm = [
            r for r in (base.get("communityAddons") or [])
            if isinstance(r, dict) and r.get("id") != addon_id
        ]
        remaining_addons = [
            a for a in (base.get("addons") or [])
            if isinstance(a, dict) and a.get("id") != addon_id
        ]
        updated = state_data.record_state_change(
            base,
            "community_addon_uninstall",
            {
                "communityAddons": remaining_comm,
                "addons": remaining_addons,
                "addonId": addon_id,
                "logs": trace_log,
                "details": details_msg,
            },
        )
        if org_id is not None:
            state_manager.save_cluster_state(user_email, cluster_name, updated, org_id=org_id)
        else:
            state_manager.save_cluster_state(user_email, cluster_name, updated)
    _invalidate_addon_details_cache(user_email, cluster_name, addon_id, org_id=org_id)

    return {
        "status": "uninstalled",
        "id": addon_id,
        "releaseName": release,
        "namespace": namespace,
        "logs": trace_log,
        "message": details_msg,
    }


@app.delete("/clusters/{cluster_name}/community-addons/{addon_id}", dependencies=[Depends(require_auth_if_configured)])
async def uninstall_cluster_community_addon(
    cluster_name: str,
    addon_id: str,
    request: Request,
    account_id: Optional[str] = None,
):
    tenant = await resolve_tenant_context(request, allow_default_email=False)
    eff = await _require_platform_scope(tenant, "clusters:addons")
    # Resolve with no overrides, matching `_uninstall_community_addon_sync`, so the gated
    # namespace is the one handed to `helm uninstall ... -n <namespace>`.
    _release, namespace, _cfg, _preset, _tracked, _base = _resolve_community_addon_target(
        tenant.user_email, cluster_name, addon_id, org_id=tenant.org_id
    )
    require_k8s_permission(eff, cluster_name, namespace, "deployments", "delete")
    connection = await _resolve_account_connection(tenant.user_email, account_id, org_id=tenant.org_id)
    return await asyncio.to_thread(
        _uninstall_community_addon_sync,
        connection,
        tenant.user_email,
        cluster_name,
        addon_id,
        tenant.org_id,
    )

_CFN_TEMPLATE_PATH = Path(__file__).resolve().parent / "templates" / "tesserak-aws-role.yml"


@app.get("/.well-known/openid-configuration")
@app.get("/api/aws/oidc/.well-known/openid-configuration")
async def get_aws_oidc_openid_configuration():
    return JSONResponse(
        content=aws_oidc.get_openid_configuration(),
        headers={"Cache-Control": "public, max-age=300"},
    )


@app.get("/.well-known/jwks.json")
@app.get("/api/aws/oidc/.well-known/jwks.json")
async def get_aws_oidc_jwks():
    jwks = await asyncio.to_thread(aws_oidc.get_jwks_document, db=get_db())
    return JSONResponse(
        content=jwks,
        headers={"Cache-Control": "public, max-age=300"},
    )


@app.get("/api/connections/oidc-bundle", dependencies=[Depends(require_auth_if_configured)])
async def get_connections_oidc_bundle(request: Request):
    try:
        tenant = await resolve_tenant_context(request, allow_default_email=False)
        await _require_platform_scope(tenant, "connectors:read")
        issuer_url = aws_oidc.get_oidc_issuer_url()
        jwks = await asyncio.to_thread(aws_oidc.get_jwks_document, db=get_db())
        return {
            "issuerUrl": issuer_url,
            "openidConfiguration": aws_oidc.get_openid_configuration(issuer_url),
            "jwks": jwks,
        }
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@app.get("/api/connections/onboarding-config", dependencies=[Depends(require_auth_if_configured)])
async def get_connections_onboarding_config(request: Request):
    try:
        tenant = await resolve_tenant_context(request, allow_default_email=False)
        await _require_platform_scope(tenant, "connectors:write")
        default_region = (
            os.getenv("TESSERAK_DEFAULT_AWS_REGION")
            or os.getenv("AWS_DEFAULT_REGION")
            or os.getenv("AWS_REGION")
            or "us-east-1"
        ).strip() or "us-east-1"
        caller_info, onboarding_meta = await asyncio.gather(
            asyncio.to_thread(connection_manager.get_assume_role_caller_identity, default_region),
            connection_manager.get_org_onboarding_metadata(tenant.org_id),
        )
        raw_s3_url = (os.getenv("TESSERAK_CFN_TEMPLATE_S3_URL") or "").strip()
        cfn_s3_url = raw_s3_url if raw_s3_url.startswith("https://") else None
        host_role_enabled = is_host_role_enabled()
        oidc_status = aws_oidc.get_oidc_issuer_status()
        return {
            "callerArn": caller_info.get("callerArn"),
            "callerError": caller_info.get("callerError"),
            "tesserakIdentifier": onboarding_meta["tesserakIdentifier"],
            "externalId": onboarding_meta["externalId"],
            "cfnQuickCreateAvailable": bool(cfn_s3_url),
            "cfnTemplateS3Url": cfn_s3_url,
            "hostRoleEnabled": host_role_enabled,
            "defaultRegion": default_region,
            "oidcIssuerUrl": oidc_status["oidcIssuerUrl"],
            "oidcReady": oidc_status["oidcReady"],
            "oidcLocalhostWarning": oidc_status["oidcLocalhostWarning"],
            "oidcSubjectTemplate": aws_oidc.OIDC_SUBJECT_TEMPLATE,
            "orgId": tenant.org_id,
        }
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@app.get("/api/connections/cloudformation-template", dependencies=[Depends(require_auth_if_configured)])
async def get_connections_cloudformation_template(request: Request):
    try:
        tenant = await resolve_tenant_context(request, allow_default_email=False)
        await _require_platform_scope(tenant, "connectors:read")
        if not _CFN_TEMPLATE_PATH.is_file():
            raise HTTPException(status_code=500, detail="CloudFormation template not found")
        yaml_text = await asyncio.to_thread(_CFN_TEMPLATE_PATH.read_text, encoding="utf-8")
        return Response(
            content=yaml_text,
            media_type="application/x-yaml",
            headers={"Content-Disposition": 'attachment; filename="tesserak-aws-role.yml"'},
        )
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@app.post("/api/connections/test", dependencies=[Depends(require_auth_if_configured)])
async def test_connection(connection: ConnectionBase, request: Request, connectionId: Optional[str] = None):
    try:
        tenant = await resolve_tenant_context(request, allow_default_email=True)
        await _require_platform_scope(tenant, "connectors:write")
        details = await connection_manager.test_connection_with_details(
            connection,
            org_id=tenant.org_id,
        )
        if details["valid"]:
            # Warn early (before save) when the verified account already backs a connector.
            # `connectionId` lets an existing connector's self-test skip its own row.
            verified_account = (
                (details.get("accountId") or "").strip()
                or (getattr(connection, "accountId", None) or "").strip()
                or None
            )
            conflict = None
            if verified_account:
                conflict = await connection_manager.find_account_conflict(
                    verified_account,
                    tenant.org_id,
                    tenant.user_email,
                    connection_type=getattr(connection, "type", "aws") or "aws",
                    exclude_connection_id=connectionId,
                )
            conflict_response: Dict[str, Any] = {
                "alreadyConnected": bool(conflict),
                "conflictScope": None,
                "conflictMessage": None,
            }
            if conflict:
                conflict["accountId"] = verified_account
                conflict_response["conflictScope"] = conflict.get("scope")
                conflict_response["conflictMessage"] = (
                    connection_manager.account_conflict_message(conflict)
                )
            return {
                "status": "success",
                "message": details["message"],
                "accountId": details["accountId"],
                "authMethod": details["authMethod"],
                "roleArn": details["roleArn"],
                "permissionTier": details["permissionTier"],
                "clusterRoleArn": details["clusterRoleArn"],
                "nodeRoleArn": details["nodeRoleArn"],
                "credentialHint": details["credentialHint"],
                **conflict_response,
            }
        raise HTTPException(status_code=400, detail=details["message"])
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=400, detail=str(e))


@app.get("/api/connections/status", response_model=List[Dict], dependencies=[Depends(require_auth_if_configured)])
async def check_connections_status(request: Request):
    try:
        tenant = await resolve_tenant_context(request, allow_default_email=False)
        await _require_platform_scope(tenant, "connectors:read")
        connections = await connection_manager.list_connections(tenant.user_email, org_id=tenant.org_id)
        if not connections:
            return []

        results = await asyncio.gather(
            *(
                connection_manager.test_connection(conn, use_cache=True, org_id=tenant.org_id)
                for conn in connections
            )
        )
        return [
            {
                "id": conn.id,
                "name": conn.accountName,
                "accountName": conn.accountName,
                "region": conn.region,
                "status": "connected" if is_valid else "disconnected",
                "message": message,
                "accountId": account_id if is_valid else None,
                "authMethod": conn.authMethod,
                "roleArn": conn.roleArn,
                "permissionTier": conn.permissionTier,
                "clusterRoleArn": conn.clusterRoleArn,
                "nodeRoleArn": conn.nodeRoleArn,
                "credentialHint": format_credential_hint(
                    conn,
                    account_id=account_id if is_valid else conn.accountId,
                ),
            }
            for conn, (is_valid, message, account_id) in zip(connections, results)
        ]
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@app.post("/api/connections", response_model=ConnectionPublic, dependencies=[Depends(require_auth_if_configured)])
async def create_connection(connection: ConnectionBase, request: Request):
    try:
        tenant = await resolve_tenant_context(request, allow_default_email=False)
        await _require_platform_scope(tenant, "connectors:write")
        created = await connection_manager.create_connection(
            connection, tenant.user_email, org_id=tenant.org_id
        )
        from resources_service import invalidate_resource_cache
        invalidate_resource_cache(tenant.user_email, org_id=tenant.org_id)
        invalidate_cluster_list_cache(tenant.user_email, org_id=tenant.org_id)
        return created.to_public()
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=400, detail=str(e))


@app.get("/api/connections", response_model=List[ConnectionPublic], dependencies=[Depends(require_auth_if_configured)])
async def list_connections(request: Request):
    try:
        tenant = await resolve_tenant_context(request, allow_default_email=False)
        await _require_platform_scope(tenant, "connectors:read")
        return await connection_manager.list_connections_public(tenant.user_email, org_id=tenant.org_id)
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=400, detail=str(e))


@app.patch("/api/connections/{connection_id}", response_model=ConnectionPublic, dependencies=[Depends(require_auth_if_configured)])
async def update_connection(connection_id: str, updates: ConnectionUpdate, request: Request):
    try:
        tenant = await resolve_tenant_context(request, allow_default_email=False)
        await _require_platform_scope(tenant, "connectors:write")
        updated = await connection_manager.update_connection(
            connection_id,
            updates,
            org_id=tenant.org_id,
        )
        if not updated:
            raise HTTPException(status_code=404, detail="Connection not found")
        from resources_service import invalidate_resource_cache
        invalidate_resource_cache(tenant.user_email, org_id=tenant.org_id)
        invalidate_cluster_list_cache(tenant.user_email, org_id=tenant.org_id)
        return updated.to_public()
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=400, detail=str(e))


@app.delete("/api/connections/{connection_id}", dependencies=[Depends(require_auth_if_configured)])
async def delete_connection(connection_id: str, request: Request):
    try:
        tenant = await resolve_tenant_context(request, allow_default_email=False)
        await _require_platform_scope(tenant, "connectors:write")
        if await connection_manager.delete_connection(connection_id, org_id=tenant.org_id):
            from resources_service import invalidate_resource_cache
            invalidate_resource_cache(tenant.user_email, org_id=tenant.org_id)
            invalidate_cluster_list_cache(tenant.user_email, org_id=tenant.org_id)
            return {"status": "success"}
        raise HTTPException(status_code=404, detail="Connection not found")
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=400, detail=str(e))

@app.get("/api/aws/regions/{account_id}", dependencies=[Depends(require_auth_if_configured)])
async def get_aws_regions(account_id: str, request: Request):
    try:
        tenant = await resolve_tenant_context(request, allow_default_email=False)
        await _require_platform_scope(tenant, "clusters:read")
        connection = await _resolve_account_connection(tenant.user_email, account_id, org_id=tenant.org_id)
        cache_key = f"regions:{tenant.org_id}:{account_id}"
        cached = _EKS_META_CACHE.get(cache_key)
        if cached and cached[0] > time.monotonic():
            return cached[1]

        def _fetch_regions_sync():
            client = _pooled_boto_client("ec2", connection, region="us-east-1", config=AWS_FAST_CFG)
            return [r['RegionName'] for r in client.describe_regions()['Regions']]

        regions = await asyncio.to_thread(_fetch_regions_sync)
        _EKS_META_CACHE[cache_key] = (time.monotonic() + 300.0, regions)
        return regions
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@app.get("/api/aws/vpcs/{account_id}/{region}", dependencies=[Depends(require_auth_if_configured)])
async def get_aws_vpcs(account_id: str, region: str, request: Request):
    try:
        tenant = await resolve_tenant_context(request, allow_default_email=False)
        await _require_platform_scope(tenant, "clusters:read")
        connection = await _resolve_account_connection(tenant.user_email, account_id, org_id=tenant.org_id)
        cache_key = f"vpcs:{tenant.org_id}:{account_id}:{region}"
        cached = _EKS_META_CACHE.get(cache_key)
        if cached and cached[0] > time.monotonic():
            return cached[1]

        def _fetch_vpcs_sync():
            client = _pooled_boto_client("ec2", connection, region=region, config=AWS_FAST_CFG)
            vpcs = []
            for vpc in client.describe_vpcs().get('Vpcs', []):
                name = ''
                for tag in vpc.get('Tags', []):
                    if tag.get('Key') == 'Name':
                        name = tag.get('Value', '')
                        break
                vpcs.append({
                    'id': vpc['VpcId'],
                    'cidr': vpc['CidrBlock'],
                    'name': name or vpc['VpcId'],
                    'isDefault': vpc.get('IsDefault', False),
                })
            return vpcs

        vpcs = await asyncio.to_thread(_fetch_vpcs_sync)
        _EKS_META_CACHE[cache_key] = (time.monotonic() + 30.0, vpcs)
        return vpcs
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@app.get("/api/aws/zones/{account_id}/{region}", dependencies=[Depends(require_auth_if_configured)])
async def get_aws_availability_zones(account_id: str, region: str, request: Request):
    try:
        tenant = await resolve_tenant_context(request, allow_default_email=False)
        await _require_platform_scope(tenant, "clusters:read")
        connection = await _resolve_account_connection(tenant.user_email, account_id, org_id=tenant.org_id)
        cache_key = f"zones:{tenant.org_id}:{account_id}:{region}"
        cached = _EKS_META_CACHE.get(cache_key)
        if cached and cached[0] > time.monotonic():
            return cached[1]

        def _fetch_zones_sync():
            client = _pooled_boto_client("ec2", connection, region=region, config=AWS_FAST_CFG)
            response = client.describe_availability_zones(
                Filters=[
                    {'Name': 'region-name', 'Values': [region]},
                    {'Name': 'state', 'Values': ['available']},
                ]
            )
            return [
                {
                    'id': zone['ZoneId'],
                    'name': zone['ZoneName'],
                    'state': zone['State'],
                    'region': zone['RegionName'],
                }
                for zone in response.get('AvailabilityZones', [])
            ]

        zones = await asyncio.to_thread(_fetch_zones_sync)
        _EKS_META_CACHE[cache_key] = (time.monotonic() + 300.0, zones)
        return zones
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@app.get("/api/aws/subnets/{account_id}/{region}/{vpc_id}", dependencies=[Depends(require_auth_if_configured)])
async def get_aws_vpc_subnets(account_id: str, region: str, vpc_id: str, request: Request):
    try:
        tenant = await resolve_tenant_context(request, allow_default_email=False)
        await _require_platform_scope(tenant, "clusters:read")
        connection = await _resolve_account_connection(tenant.user_email, account_id, org_id=tenant.org_id)
        cache_key = f"subnets:{tenant.org_id}:{account_id}:{region}:{vpc_id}"
        cached = _EKS_META_CACHE.get(cache_key)
        if cached and cached[0] > time.monotonic():
            return cached[1]

        def _fetch_subnets_sync():
            client = _pooled_boto_client("ec2", connection, region=region, config=AWS_FAST_CFG)
            subnets = []
            for sub in client.describe_subnets(Filters=[{"Name": "vpc-id", "Values": [vpc_id]}]).get("Subnets", []):
                name = next((t.get("Value", "") for t in sub.get("Tags", []) if t.get("Key") == "Name"), "")
                map_public = bool(sub.get("MapPublicIpOnLaunch", False))
                is_public = map_public or ("public" in name.lower())
                subnets.append({
                    "id": sub["SubnetId"],
                    "name": name or sub["SubnetId"],
                    "cidr": sub.get("CidrBlock", ""),
                    "availabilityZone": sub.get("AvailabilityZone", ""),
                    "isPublic": is_public,
                    # Separate from is_public: EKS keys its public-IP rule off this attribute
                    # alone, while is_public also matches a "public" substring in the Name tag.
                    "mapPublicIpOnLaunch": map_public,
                    "availableIpAddressCount": sub.get("AvailableIpAddressCount"),
                })
            subnets.sort(key=lambda s: (not s["isPublic"], s["availabilityZone"], s["name"]))
            return subnets

        subnets = await asyncio.to_thread(_fetch_subnets_sync)
        _EKS_META_CACHE[cache_key] = (time.monotonic() + 60.0, subnets)
        return subnets
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


def _get_eks_ami_sync(
    connection: Any,
    region: str,
    ami_type: str,
    kubernetes_version: Optional[str] = None,
) -> Dict[str, Any]:
    clean_ami_type = (ami_type or "amazon-linux-2023/x86_64/standard").strip().lstrip("/")
    if clean_ami_type not in _ALLOWED_EKS_AMI_TYPES:
        raise HTTPException(
            status_code=400,
            detail=f"Unsupported AMI type '{clean_ami_type}'. Allowed values: {', '.join(_ALLOWED_EKS_AMI_TYPES.keys())}",
        )

    target_k8s = (kubernetes_version or "").strip()
    if not target_k8s:
        supported = _get_eks_supported_versions_sync(connection, region)
        target_k8s = supported.get("latest") or "1.35"

    cache_key = f"eks_ami:{region}:{target_k8s}:{clean_ami_type}"
    cached = _EKS_META_CACHE.get(cache_key)
    if cached and cached[0] > time.monotonic():
        return cached[1]

    ssm = _pooled_boto_client("ssm", connection, region=region, config=AWS_FAST_CFG)

    candidate_versions = [target_k8s]
    if not kubernetes_version:
        supported = _get_eks_supported_versions_sync(connection, region)
        for v in supported.get("versions", []):
            ver = v.get("version")
            if ver and ver not in candidate_versions:
                candidate_versions.append(ver)

    last_err = None
    for ver in candidate_versions[:4]:
        param_name = f"/aws/service/eks/optimized-ami/{ver}/{clean_ami_type}/recommended/image_id"
        try:
            resp = ssm.get_parameter(Name=param_name)
            param = resp.get("Parameter", {})
            last_mod = param.get("LastModifiedDate")
            result = {
                "amiId": param.get("Value", ""),
                "amiType": clean_ami_type,
                "amiLabel": _ALLOWED_EKS_AMI_TYPES[clean_ami_type],
                "kubernetesVersion": ver,
                "region": region,
                "parameterName": param_name,
                "lastModified": last_mod.isoformat() if hasattr(last_mod, "isoformat") else last_mod,
            }
            _EKS_META_CACHE[cache_key] = (time.monotonic() + 300.0, result)
            return result
        except ssm.exceptions.ParameterNotFound as exc:
            last_err = exc
            if kubernetes_version:
                break

    raise HTTPException(
        status_code=404,
        detail=f"No recommended AWS EKS AMI found in {region} for Kubernetes {target_k8s} ({clean_ami_type}): {last_err}",
    )


@app.get("/api/aws/eks-ami/{account_id}/{region}", dependencies=[Depends(require_auth_if_configured)])
async def get_eks_recommended_ami(
    account_id: str,
    region: str,
    request: Request,
    ami_type: str = "amazon-linux-2023/x86_64/standard",
    kubernetes_version: Optional[str] = None,
):
    try:
        tenant = await resolve_tenant_context(request, allow_default_email=False)
        await _require_platform_scope(tenant, "clusters:read")
        connection = await connection_manager.get_catalog_connection(
            tenant.user_email, account_id, org_id=tenant.org_id
        )
        if not connection:
            raise HTTPException(
                status_code=400,
                detail="No active connection or platform catalog credentials found",
            )
        return await asyncio.to_thread(_get_eks_ami_sync, connection, region, ami_type, kubernetes_version)
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Failed to fetch recommended EKS AMI: {str(e)}")


_EC2_CATALOG_TTL_SECONDS = 86400  # 24 hours persistent DB cache per AWS region
_EC2_WARMING_REGIONS: set[str] = set()
_PREFERRED_FAMILY_ORDER = {
    "t3": 0,
    "t3a": 1,
    "t4g": 2,
    "t2": 3,
    "m6i": 4,
    "m7i": 5,
    "m6a": 6,
    "m5": 7,
    "m6g": 8,
    "m7g": 9,
    "c6i": 10,
    "c7i": 11,
    "c5": 12,
    "c6g": 13,
    "c7g": 14,
    "r6i": 15,
    "r7i": 16,
    "r5": 17,
    "r6g": 18,
    "r7g": 19,
    "g5": 20,
    "g4dn": 21,
    "g6": 22,
    "g5g": 23,
    "p4d": 24,
    "p5": 25,
    "inf2": 26,
    "inf1": 27,
    "trn1": 28,
}
_SIZE_ORDER = {
    "nano": 0,
    "micro": 1,
    "small": 2,
    "medium": 3,
    "large": 4,
    "xlarge": 5,
    "2xlarge": 6,
    "3xlarge": 7,
    "4xlarge": 8,
    "6xlarge": 9,
    "8xlarge": 10,
    "9xlarge": 11,
    "12xlarge": 12,
    "16xlarge": 13,
    "18xlarge": 14,
    "24xlarge": 15,
    "32xlarge": 16,
    "48xlarge": 17,
}


def _serialize_ec2_instance_type(item: Dict[str, Any]) -> Dict[str, Any]:
    itype = str(item.get("InstanceType") or "")
    parts = itype.split(".", 1)
    family = parts[0] if parts else itype
    size_label = parts[1] if len(parts) > 1 else ""
    vcpus = int((item.get("VCpuInfo") or {}).get("DefaultVCpus") or 0)
    mem_mib = int((item.get("MemoryInfo") or {}).get("SizeInMiB") or 0)
    memory_gib = round(mem_mib / 1024.0, 2)
    if memory_gib.is_integer():
        memory_gib = int(memory_gib)
    archs = list((item.get("ProcessorInfo") or {}).get("SupportedArchitectures") or [])
    gpus = list((item.get("GpuInfo") or {}).get("Gpus") or [])
    neurons = list((item.get("NeuronInfo") or {}).get("NeuronDevices") or [])

    if any(g.get("Manufacturer") == "NVIDIA" for g in gpus):
        category = "nvidia"
    elif neurons or item.get("NeuronInfo"):
        category = "neuron"
    elif gpus:
        category = "other-gpu"
    else:
        category = "standard"

    gpu_summary = ""
    if gpus:
        g0 = gpus[0]
        gcount = sum(int(g.get("Count") or 1) for g in gpus)
        gpu_summary = f"{gcount}x {g0.get('Manufacturer', '')} {g0.get('Name', '')}".strip()
    elif neurons:
        n0 = neurons[0]
        ncount = sum(int(n.get("Count") or 1) for n in neurons)
        gpu_summary = f"{ncount}x AWS {n0.get('Name', 'Neuron')}".strip()

    return {
        "instanceType": itype,
        "family": family,
        "size": size_label,
        "vcpus": vcpus,
        "memoryGiB": memory_gib,
        "architectures": archs,
        "category": category,
        "accelerator": gpu_summary or None,
        "currentGeneration": bool(item.get("CurrentGeneration", True)),
        "freeTierEligible": bool(item.get("FreeTierEligible", False)),
        "bareMetal": bool(item.get("BareMetal", False)),
    }


def _sort_instance_types(items: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    return sorted(
        items,
        key=lambda t: (
            bool(t.get("bareMetal")),
            not bool(t.get("currentGeneration")),
            _PREFERRED_FAMILY_ORDER.get(str(t.get("family")), 999),
            str(t.get("family")),
            _SIZE_ORDER.get(str(t.get("size")), 99),
            t.get("vcpus", 0),
            str(t.get("instanceType")),
        ),
    )


def _filter_instance_types_for_ami(catalog: List[Dict[str, Any]], ami_type: str) -> List[Dict[str, Any]]:
    clean_ami = (ami_type or "amazon-linux-2023/x86_64/standard").strip().lower()
    want_arm = "/arm64/" in clean_ami
    want_arch = "arm64" if want_arm else "x86_64"
    if clean_ami.endswith("/nvidia"):
        want_cat = "nvidia"
    elif clean_ami.endswith("/neuron"):
        want_cat = "neuron"
    else:
        want_cat = "standard"

    return [
        t
        for t in catalog
        if want_arch in (t.get("architectures") or []) and t.get("category") == want_cat
    ]


def _get_cached_ec2_catalog_only(region: str) -> Optional[Tuple[List[Dict[str, Any]], str]]:
    clean_region = (region or "us-east-1").strip()
    mem_key = f"ec2_instance_types:{clean_region}"
    db_key = f"ec2_instance_types:{clean_region}"

    cached = _EKS_META_CACHE.get(mem_key)
    if cached and cached[0] > time.monotonic():
        return cached[1], "memory-cache"

    try:
        db = get_db()
        with db.session_scope() as session:
            row = (
                session.query(AwsCatalogCacheRecord)
                .filter(AwsCatalogCacheRecord.cache_key == db_key)
                .first()
            )
            if row and row.updated_at:
                age_sec = (_utcnow_naive() - row.updated_at).total_seconds()
                if age_sec < _EC2_CATALOG_TTL_SECONDS and isinstance(row.payload_json, list):
                    _EKS_META_CACHE[mem_key] = (time.monotonic() + 3600.0, row.payload_json)
                    return row.payload_json, "db-cache"
    except Exception as db_exc:
        logger.warning(f"EC2 catalog DB cache read skipped: {db_exc}")
    return None


def _load_ec2_catalog_sync(connection: Any, region: str, refresh: bool = False) -> Tuple[List[Dict[str, Any]], str]:
    clean_region = (region or getattr(connection, "region", None) or "us-east-1").strip()
    mem_key = f"ec2_instance_types:{clean_region}"
    db_key = f"ec2_instance_types:{clean_region}"

    if not refresh:
        cached_hit = _get_cached_ec2_catalog_only(clean_region)
        if cached_hit:
            return cached_hit

    ec2 = _pooled_boto_client(
        "ec2",
        connection,
        region=clean_region,
        config=Config(connect_timeout=5, read_timeout=30, retries={"max_attempts": 2}),
    )
    paginator = ec2.get_paginator("describe_instance_types")
    serialized: List[Dict[str, Any]] = []
    for page in paginator.paginate(PaginationConfig={"PageSize": 100}):
        for raw in page.get("InstanceTypes", []):
            serialized.append(_serialize_ec2_instance_type(raw))

    catalog = _sort_instance_types(serialized)
    _EKS_META_CACHE[mem_key] = (time.monotonic() + 3600.0, catalog)

    try:
        db = get_db()
        with db.session_scope() as session:
            existing = (
                session.query(AwsCatalogCacheRecord)
                .filter(AwsCatalogCacheRecord.cache_key == db_key)
                .first()
            )
            if existing:
                existing.payload_json = catalog
                existing.updated_at = _utcnow_naive()
            else:
                session.add(
                    AwsCatalogCacheRecord(
                        cache_key=db_key,
                        payload_json=catalog,
                        updated_at=_utcnow_naive(),
                    )
                )
    except Exception as db_exc:
        logger.warning(f"EC2 catalog DB cache write skipped: {db_exc}")

    return catalog, "aws-live"


async def _warm_ec2_instance_catalog(connection: Any, region: str) -> None:
    clean_region = (region or "us-east-1").strip()
    mem_key = f"ec2_instance_types:{clean_region}"
    cached = _EKS_META_CACHE.get(mem_key)
    if (cached and cached[0] > time.monotonic()) or clean_region in _EC2_WARMING_REGIONS:
        return
    _EC2_WARMING_REGIONS.add(clean_region)
    try:
        await asyncio.to_thread(_load_ec2_catalog_sync, connection, clean_region, False)
    except Exception as exc:
        logger.debug(f"Background EC2 catalog warm skipped for {clean_region}: {exc}")
    finally:
        _EC2_WARMING_REGIONS.discard(clean_region)


@app.get("/api/aws/eks-instance-types/{account_id}/{region}", dependencies=[Depends(require_auth_if_configured)])
async def get_eks_compatible_instance_types(
    account_id: str,
    region: str,
    request: Request,
    ami_type: str = "amazon-linux-2023/x86_64/standard",
    refresh: bool = False,
):
    try:
        tenant = await resolve_tenant_context(request, allow_default_email=False)
        await _require_platform_scope(tenant, "clusters:read")
        if not refresh:
            cached_hit = await asyncio.to_thread(_get_cached_ec2_catalog_only, region)
            if cached_hit:
                catalog, source = cached_hit
                compatible = _filter_instance_types_for_ami(catalog, ami_type)
                return {
                    "region": region,
                    "amiType": ami_type,
                    "source": source,
                    "totalCatalogCount": len(catalog),
                    "count": len(compatible),
                    "instanceTypes": compatible,
                }

        connection = await connection_manager.get_catalog_connection(
            tenant.user_email, account_id, org_id=tenant.org_id
        )
        if not connection:
            raise HTTPException(
                status_code=400,
                detail="No active connection or platform catalog credentials found",
            )
        catalog, source = await asyncio.to_thread(_load_ec2_catalog_sync, connection, region, refresh)
        compatible = _filter_instance_types_for_ami(catalog, ami_type)
        return {
            "region": region,
            "amiType": ami_type,
            "source": source,
            "totalCatalogCount": len(catalog),
            "count": len(compatible),
            "instanceTypes": compatible,
        }
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Failed to fetch EC2 instance types: {str(e)}")


from tesserak_router import public_router as tesserak_public_router, router as tesserak_router
from cluster_access import router as cluster_access_router
from cluster_explorer import (
    router as cluster_explorer_router,
    shutdown_overview_refresher,
    startup_overview_refresher,
)
from toolbox import router as toolbox_router, shutdown_toolbox, startup_toolbox
app.include_router(tesserak_public_router)
app.include_router(tesserak_router)
app.include_router(org_context_router)
app.include_router(org_portability_router)
app.include_router(rbac_policy_router)
app.include_router(cluster_access_router)
app.include_router(cluster_explorer_router)
app.include_router(toolbox_router)
app.add_event_handler("startup", startup_toolbox)
app.add_event_handler("shutdown", shutdown_toolbox)
app.add_event_handler("startup", startup_overview_refresher)
app.add_event_handler("shutdown", shutdown_overview_refresher)
