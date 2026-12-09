"""Verified, read-only operator access to administrator-enrolled commercial EKS clusters.

TESSERAK_CLUSTER_ACCESS_FILE is a trusted, read-only JSON file containing
{"bindings": [{"issuer": ..., "subject": ..., "clusterArn": ..., "roleArn": ...,
"endpoint": ..., "caSha256": ..., "namespace": ...}]}. Namespace is optional.
caSha256 is the lowercase SHA-256 of the DER-encoded EKS CA certificate. For
the local issuer ``urn:tesserak:email``, the administrator must independently
verify ownership of an *existing* production email account and pin its integer
``emailUserCreatedAt``. Never pre-enroll a mailbox or a development database.

Each operator gets a distinct, pre-existing IAM role and Kubernetes access
entry/RBAC mapping. Its trust policy must restrict federation to the dedicated
broker workload's issuer, subject and audience; it needs eks:DescribeCluster
on the enrolled ARN. TESSERAK_CLUSTER_BROKER_TOKEN_FILE is that workload's
rotating projected OIDC token, not an operator token or a connector. Neither
the broker identity nor the separate toolbox controller is used for K8s reads.
No AWS keys, K8s tokens, or arbitrary request forwarding are exposed by routes.
"""
import asyncio
import base64
import hashlib
import http.client
import httpx
import inspect
import json as jsonlib
import logging
import os
import re
import socket
import ssl
import stat
import time
import uuid
from collections import OrderedDict
from collections.abc import Mapping
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from datetime import datetime, timezone
from functools import lru_cache
from typing import Any, Optional
from urllib.parse import urlencode, urlsplit

import boto3
from botocore import UNSIGNED
from botocore.auth import SigV4QueryAuth
from botocore.awsrequest import AWSRequest
from botocore.config import Config
from botocore.credentials import Credentials
from botocore.exceptions import BotoCoreError, ClientError
from fastapi import APIRouter, Depends, HTTPException, Request, Response
from sqlalchemy.exc import SQLAlchemyError

import auth
from connections import (
    ConnectionManager,
    get_boto_client,
    normalize_principal_arn,
    resolve_connection_credentials_sync,
)
from db import (
    ClusterAccessAuditRecord,
    MetadataCacheRecord,
    OrgMembershipRecord,
    OrganizationRecord,
    ensure_user_workspace,
    get_db,
    normalize_email,
)
from rbac_policy import can_k8s_permission, resolve_effective_permissions
from state_manager import StateManager

logger = logging.getLogger("tesserak.cluster_access")
router = APIRouter()
EMAIL_ISSUER = "urn:tesserak:email"
_NAME = r"[A-Za-z0-9][A-Za-z0-9_-]{0,99}"
_REGION = r"[a-z]{2}-[a-z]+-[1-9][0-9]?"
_ARN = re.compile(rf"arn:aws:eks:({_REGION}):([0-9]{{12}}):cluster/({_NAME})")
_DNS_LABEL = r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?"
_DNS_NAME = rf"{_DNS_LABEL}(?:\.{_DNS_LABEL})*"
_SSAR = "/apis/authorization.k8s.io/v1/selfsubjectaccessreviews"
_JSON_BYTES = 4 * 1024 * 1024
_LOG_BYTES = 256 * 1024


def _unauthorized():
    return HTTPException(401, "A current verified operator session is required.")


# Kubernetes rejects an unmapped IAM principal with a bare "Unauthorized" status body,
# which is indistinguishable from an expired Tesserak session in the UI. Always restate
# the actionable cause so operators never spend time on Tesserak RBAC for a 401.
K8S_401_HINT = (
    "Kubernetes cluster rejected the workspace AWS IAM identity (401 Unauthorized). "
    "If this EKS cluster was created outside Tesserak, grant access to the workspace IAM role "
    "via EKS Access Entries or the kube-system/aws-auth ConfigMap."
)


def _k8s_error_detail(status, data):
    """Build an actionable error detail for a failed Kubernetes API response."""
    upstream = f"Kubernetes API returned HTTP {status}."
    try:
        err_obj = jsonlib.loads(data)
        if isinstance(err_obj, dict) and err_obj.get("message"):
            upstream = str(err_obj["message"])
    except Exception:
        pass
    if status == 401:
        suffix = "" if upstream in ("Unauthorized", "") else f" Upstream message: {upstream}."
        return f"{K8S_401_HINT}{suffix}"
    return upstream


def _denied():
    return HTTPException(403, "This operator is not authorized for the requested cluster or scope.")


def _unavailable():
    return HTTPException(503, "Delegated cluster access is not configured correctly.")


def _unreachable():
    return HTTPException(502, "The enrolled Kubernetes API could not be reached or verified.")


def _live(exp):
    if type(exp) is not int or exp <= time.time():
        raise _unauthorized()


def _owner(issuer, sub, created_at):
    identity = jsonlib.dumps([issuer, sub, created_at], separators=(",", ":"), ensure_ascii=True)
    return hashlib.sha256(identity.encode("ascii")).hexdigest()


@dataclass(frozen=True)
class _Principal:
    issuer: str
    principal_id: str
    expires_at: int
    created_at: Optional[int] = None

    @property
    def subject(self):
        return _owner(self.issuer, self.principal_id, self.created_at)


def _email_record_created_at(email):
    try:
        with auth.get_db().session_scope() as session:
            row = session.get(auth.UserRecord, email)
            if not row or not row.password_hash or row.auth_provider != "email":
                raise _unauthorized()
            return row.created_at
    except SQLAlchemyError:
        raise HTTPException(503, "The email session verifier is unavailable.") from None


async def _verified_principal(request: Request) -> _Principal:
    values = request.headers.getlist("authorization")
    if len(values) != 1 or len(values[0]) > 32768:
        raise _unauthorized()
    bearer = re.fullmatch(r"Bearer ([^\s,]+)", values[0], re.IGNORECASE | re.ASCII)
    if not bearer:
        raise _unauthorized()
    token = bearer[1]
    if token.startswith("tesserak."):
        # A development OTP preview is not proof of mailbox ownership.
        if not os.getenv("SMTP_HOST", "").strip():
            raise _unauthorized()
        try:
            claims = await asyncio.to_thread(auth.verify_email_session_token, token)
        except SQLAlchemyError:
            raise HTTPException(503, "The email session verifier is unavailable.") from None
        except (ValueError, TypeError, AttributeError, UnicodeError):
            raise _unauthorized() from None
        sub = claims.get("sub")
        if not isinstance(sub, str) or not auth._is_valid_email_syntax(sub):
            raise _unauthorized()
        if sub != sub.lower() or sub != claims.get("email") or len(sub) > 255:
            raise _unauthorized()
        exp = claims.get("exp")
        _live(exp)
        created_at = await asyncio.to_thread(_email_record_created_at, sub)
        if type(claims.get("iat")) is not int or not created_at <= claims["iat"] <= time.time():
            raise _unauthorized()
        return _Principal(EMAIL_ISSUER, sub, exp, created_at)

    if auth.auth0_verifier is None:
        raise _unauthorized()
    # require_auth() in the installed SDK returns the verified claims mapping
    # directly, not a user/profile object; never decode an unverified JWT here.
    claims = await auth.require_auth_if_configured(request)
    if not isinstance(claims, Mapping):
        raise _unauthorized()
    domain = auth.get_configured_auth0_domain()
    issuer = f"https://{domain}/" if domain else ""
    sub, exp = claims.get("sub"), claims.get("exp")
    if (not issuer or claims.get("iss") != issuer or not _subject_string(sub) or sub.endswith("@clients")
            or claims.get("gty") == "client-credentials" or "act" in claims or "cnf" in claims):
        raise _unauthorized()
    _live(exp)
    return _Principal(issuer, sub, exp)


def _subject_string(value):
    return (isinstance(value, str) and 0 < len(value) <= 512 and all(c.isprintable() for c in value)
            and value == value.strip())


def _admin_file(env_name, limit):
    path = os.environ.get(env_name, "")
    if not os.path.isabs(path):
        raise _unavailable()
    try:
        with os.fdopen(os.open(path, os.O_RDONLY | getattr(os, "O_NONBLOCK", 0)), "rb") as stream:
            info = os.fstat(stream.fileno())
            if not stat.S_ISREG(info.st_mode) or info.st_mode & (stat.S_IWGRP | stat.S_IWOTH):
                raise _unavailable()
            if hasattr(os, "geteuid") and info.st_uid not in {0, os.geteuid()}:
                raise _unavailable()
            data = stream.read(limit + 1)
    except OSError:
        raise _unavailable() from None
    if not data or len(data) > limit:
        raise _unavailable()
    return data


@dataclass(frozen=True)
class _Binding:
    issuer: str
    principal_id: str
    created_at: Optional[int]
    cluster_arn: str
    account: str
    region: str
    name: str
    role_arn: str
    endpoint: str
    ca_sha256: str
    namespace: Optional[str]

    @property
    def subject(self):
        return _owner(self.issuer, self.principal_id, self.created_at)


def _binding(item):
    allowed = {"issuer", "subject", "emailUserCreatedAt", "clusterArn", "roleArn",
               "endpoint", "caSha256", "namespace"}
    if not isinstance(item, dict) or set(item) - allowed:
        raise ValueError()
    issuer, sub = item["issuer"], item["subject"]
    created = item.get("emailUserCreatedAt")
    if not _subject_string(sub):
        raise ValueError()
    if issuer == EMAIL_ISSUER:
        if type(created) is not int or created <= 0:
            raise ValueError()
    elif created is not None or not re.fullmatch(rf"https://{_DNS_NAME}/", issuer):
        raise ValueError()
    match = _ARN.fullmatch(item["clusterArn"])
    if not match:
        raise ValueError()
    region, account, name = match.groups()
    if region.startswith("cn-") or not re.fullmatch(
        rf"arn:aws:iam::{account}:role/(?:[A-Za-z0-9+=,.@_-]+/)*[A-Za-z0-9+=,.@_-]{{1,64}}",
        item["roleArn"],
    ):
        raise ValueError()
    endpoint = _endpoint(item["endpoint"], region)
    if not re.fullmatch("[0-9a-f]{64}", item["caSha256"]):
        raise ValueError()
    ns = item.get("namespace")
    if ns is not None and not re.fullmatch(_DNS_LABEL, ns):
        raise ValueError()
    return _Binding(issuer, sub, created, item["clusterArn"], account, region, name,
                    item["roleArn"], endpoint, item["caSha256"], ns)


def _endpoint(endpoint, region):
    # Canonical HTTPS only: no userinfo, escapes, ports, IPs, paths, or query.
    if not isinstance(endpoint, str) or not re.fullmatch(r"https://[A-Za-z0-9.-]{1,253}", endpoint):
        raise ValueError()
    host = endpoint[8:].lower()
    if not re.fullmatch(_DNS_NAME, host) or not host.endswith((f".{region}.eks.amazonaws.com", f".{region}.api.aws")):
        raise ValueError()
    return "https://" + host


def _unique_pairs(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError()
        result[key] = value
    return result


def _bindings():
    if not os.environ.get("TESSERAK_CLUSTER_ACCESS_FILE"):
        return {}
    return _parse_bindings(_admin_file("TESSERAK_CLUSTER_ACCESS_FILE", 1024 * 1024))


@lru_cache(maxsize=1)
def _parse_bindings(contents):
    # Key by contents, never by mtime: file revocation takes effect even when
    # timestamps collide. Concurrent discovery need not repeatedly parse JSON.
    try:
        doc = jsonlib.loads(contents, object_pairs_hook=_unique_pairs)
        if not isinstance(doc, dict) or set(doc) != {"bindings"} or not isinstance(doc["bindings"], list):
            raise ValueError()
        records, targets, roles = {}, {}, {}
        for item in doc["bindings"]:
            b = _binding(item)
            key = (b.subject, b.cluster_arn)
            pins = (b.endpoint, b.ca_sha256)
            if (key in records or targets.setdefault(b.cluster_arn, pins) != pins
                    or roles.setdefault(b.role_arn.lower(), b.subject) != b.subject):
                raise ValueError()
            records[key] = b
        return records
    except (ValueError, TypeError, KeyError, RecursionError):
        raise _unavailable() from None


def _target_arn(account, region, name):
    arn = f"arn:aws:eks:{region}:{account}:cluster/{name}"
    if not _ARN.fullmatch(arn):
        raise HTTPException(400, "Invalid EKS account, region or cluster name.")
    return arn


def _lookup(subject, arn):
    binding = _bindings().get((subject, arn))
    if not binding:
        raise _denied()
    return binding


def _has_cluster_k8s_view(eff: Any, cluster_name: str) -> bool:
    if eff is None:
        return True
    for rule in getattr(eff, "allow_rules", []) or []:
        clusters = rule.get("clusters") or []
        if "*" not in clusters and cluster_name not in clusters and not any(
            ":cluster/" in rc and rc.rsplit("/", 1)[-1] == cluster_name for rc in clusters
        ):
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


@router.get("/api/kubernetes/clusters")
async def list_clusters(request: Request, response: Response, refresh: bool = False):
    if os.environ.get("TESSERAK_CLUSTER_ACCESS_FILE"):
        principal = await _verified_principal(request)
        records = await asyncio.to_thread(_bindings)
        _live(principal.expires_at)
        response.headers["Cache-Control"] = "private, no-store"
        return {"clusters": [
            {"accountId": b.account, "region": b.region, "name": b.name, "accessMode": "read",
             "namespace": b.namespace}
            for (owner, _), b in sorted(records.items()) if owner == principal.subject
        ]}
    user_email, _, _ = await _connector_identity(request)
    org_id = await _resolve_connector_org_id(request, user_email)
    clusters = await _list_connector_clusters(user_email, refresh=refresh, org_id=org_id)
    if org_id is not None and user_email:
        try:
            eff = await asyncio.to_thread(resolve_effective_permissions, org_id, user_email, db=get_db())
        except Exception as exc:
            raise HTTPException(503, "RBAC policy resolution unavailable.") from exc
        clusters = [c for c in clusters if _has_cluster_k8s_view(eff, str(c.get("name") or ""))]
    response.headers["Cache-Control"] = "private, no-store"
    return {"clusters": clusters}


@dataclass(frozen=True)
class _Connection:
    tls: ssl.SSLContext = field(repr=False)
    token: str = field(repr=False)
    expires_at: float


def _connect(binding):
    """Only an unsigned STS exchange and explicitly returned temporary keys."""
    try:
        token = _admin_file("TESSERAK_CLUSTER_BROKER_TOKEN_FILE", 65536).decode("ascii").strip()
        if not token or any(c.isspace() for c in token):
            raise _unavailable()
        regional_sts = f"https://sts.{binding.region}.amazonaws.com"
        session = boto3.Session(region_name=binding.region)
        options = dict(region_name=binding.region, verify=True)
        limits = dict(connect_timeout=3, read_timeout=8, retries={"total_max_attempts": 2}, proxies={})
        sts = session.client("sts", endpoint_url=regional_sts, **options,
                             config=Config(signature_version=UNSIGNED, **limits))
        name = "tesserak-" + binding.subject[:24] + "-" + os.urandom(8).hex()
        try:
            out = sts.assume_role_with_web_identity(RoleArn=binding.role_arn, RoleSessionName=name,
                                                    WebIdentityToken=token, DurationSeconds=900)
        finally:
            sts.close()
        role = binding.role_arn.rsplit("/", 1)[1]
        if out["AssumedRoleUser"]["Arn"] != f"arn:aws:sts::{binding.account}:assumed-role/{role}/{name}":
            raise _denied()
        creds = out["Credentials"]
        keys = [creds.get(k) for k in ("AccessKeyId", "SecretAccessKey", "SessionToken")]
        if not all(isinstance(k, str) and k.strip() for k in keys):
            raise _unavailable()
        expires = creds["Expiration"].timestamp()
        if expires <= time.time():
            raise _unavailable()
        eks = session.client("eks", endpoint_url=f"https://eks.{binding.region}.amazonaws.com",
                             aws_access_key_id=keys[0], aws_secret_access_key=keys[1],
                             aws_session_token=keys[2], config=Config(signature_version="v4", **limits),
                             **options)
        try:
            cluster = eks.describe_cluster(name=binding.name)["cluster"]
        finally:
            eks.close()
        if (cluster["arn"], cluster["name"], _endpoint(cluster["endpoint"], binding.region)) != (
            binding.cluster_arn, binding.name, binding.endpoint
        ):
            raise _unreachable()
        ca = base64.b64decode(cluster["certificateAuthority"]["data"], validate=True).decode("ascii")
        if ca.count("-----BEGIN CERTIFICATE-----") != 1:
            raise _unreachable()
        der = ssl.PEM_cert_to_DER_cert(ca)
        if hashlib.sha256(der).hexdigest() != binding.ca_sha256:
            raise _unreachable()
        tls = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
        tls.minimum_version = ssl.TLSVersion.TLSv1_2
        tls.load_verify_locations(cadata=der)
        # EKS verifies a presigned regional GetCallerIdentity whose signature
        # covers x-k8s-aws-id; these credentials never leave this process.
        request = AWSRequest(method="GET", url=regional_sts + "/?Action=GetCallerIdentity&Version=2011-06-15",
                             headers={"x-k8s-aws-id": binding.name})
        SigV4QueryAuth(Credentials(*keys), "sts", binding.region, expires=60).add_auth(request)
        signed = base64.urlsafe_b64encode(request.url.encode("ascii")).rstrip(b"=").decode("ascii")
        return _Connection(tls, "k8s-aws-v1." + signed, min(expires, time.time() + 55))
    except ClientError as error:
        status = error.response.get("ResponseMetadata", {}).get("HTTPStatusCode")
        if status in {401, 403, 404}:
            raise HTTPException(status, "The enrolled EKS role or cluster is unavailable to this operator.") from None
        raise _unreachable() from None
    except (BotoCoreError, KeyError, ValueError, TypeError, AttributeError, OSError):
        raise _unreachable() from None


def _ssar(body, namespace):
    if not isinstance(body, dict) or body.get("kind") != "SelfSubjectAccessReview" \
            or body.get("apiVersion") != "authorization.k8s.io/v1":
        raise _denied()
    spec = body.get("spec")
    attrs = spec.get("resourceAttributes") if isinstance(spec, dict) else None
    if not isinstance(attrs, dict) or not set(attrs) <= {
        "group", "version", "resource", "subresource", "name", "namespace", "verb"
    } or attrs.get("verb") not in {"get", "list"} or not attrs.get("resource"):
        raise _denied()
    if namespace is not None and attrs.get("namespace") != namespace:
        raise _denied()
    if any(not isinstance(value, str) or len(value) > 512 for value in attrs.values()):
        raise _denied()
    if attrs.get("subresource") and not (attrs.get("resource") == "pods" and attrs["subresource"] == "log"):
        raise _denied()
    # Rebuild rather than pass through unexpected top-level/spec fields.
    return {"apiVersion": "authorization.k8s.io/v1", "kind": "SelfSubjectAccessReview",
            "spec": {"resourceAttributes": attrs}}


def _route(method, path, namespace, metadata_only):
    if (method != "GET" or not isinstance(path, str) or len(path) > 1024
            or not re.fullmatch(r"/[A-Za-z0-9.:-]+(?:/[A-Za-z0-9.:-]+)*", path)
            or any(p in {".", ".."} for p in path.split("/"))):
        raise _denied()
    parts = path.split("/")[1:]
    if path in {"/version", "/api", "/apis", "/api/v1"}:
        return "discovery"
    if parts[:2] == ["api", "v1"]:
        core, tail = True, parts[2:]
    elif parts[0] == "apis" and len(parts) >= 2 and re.fullmatch(_DNS_NAME, parts[1]):
        if len(parts) == 2:
            return "discovery"
        if not re.fullmatch(_DNS_LABEL, parts[2]):
            raise _denied()
        core, tail = False, parts[3:]
        if not tail:
            return "discovery"
    else:
        raise _denied()
    ns = None
    if len(tail) >= 3 and tail[0] == "namespaces":
        ns, tail = tail[1], tail[2:]
        if not re.fullmatch(_DNS_LABEL, ns):
            raise _denied()
    if namespace is not None and namespace != ns:
        raise _denied()
    resource = tail[0]
    if not re.fullmatch(r"[a-z][a-z0-9-]*", resource) or resource in {
        "proxy", "watch", "redirect", "finalize", "status", "exec", "attach", "portforward"
    }:
        raise _denied()
    if core and resource in {"secrets", "configmaps"} and not metadata_only:
        raise _denied()
    if len(tail) == 3 and core and ns and resource == "pods" and tail[-1] == "log" and not metadata_only:
        return "log"
    if len(tail) not in {1, 2}:
        raise _denied()
    return "list" if len(tail) == 1 else "get"


def _query(params, kind):
    values = dict(params or {})
    if kind == "log":
        allowed = {"container", "previous", "tailLines", "limitBytes", "follow", "timestamps"}
        values.setdefault("tailLines", 200)
        values.setdefault("limitBytes", _LOG_BYTES)
    elif kind == "list":
        allowed = {"limit", "continue", "fieldSelector", "labelSelector", "resourceVersion", "timeoutSeconds"}
        values.setdefault("limit", 250)
    else:
        allowed = {"resourceVersion"} if kind == "get" else set()
    if not set(values) <= allowed:
        raise _denied()
    for key, value in values.items():
        if key in {"previous", "timestamps", "follow"}:
            value = str(value).lower()
            if value not in {"true", "false"} or (key == "follow" and value != "false"):
                raise _denied()
            values[key] = value
        elif key in {"limit", "tailLines", "limitBytes", "timeoutSeconds"}:
            maximum = {"limit": 500, "tailLines": 2000, "limitBytes": _LOG_BYTES, "timeoutSeconds": 15}[key]
            if not re.fullmatch(r"[0-9]{1,6}", str(value)) or not 1 <= int(value) <= maximum:
                raise _denied()
        elif not isinstance(value, str) or len(value) > 8192 or not value.isprintable():
            raise _denied()
    return urlencode(values)


def _metadata(value, kind):
    expected = "PartialObjectMetadataList" if kind == "list" else "PartialObjectMetadata"
    if not isinstance(value, dict) or value.get("kind") != expected or value.get("apiVersion") != "meta.k8s.io/v1":
        raise _unreachable()

    def item(obj):
        if not isinstance(obj, dict) or not isinstance(obj.get("metadata"), dict):
            raise _unreachable()
        safe = {k: v for k, v in obj["metadata"].items()
                if k in {"name", "namespace", "uid", "resourceVersion", "creationTimestamp", "generation"}}
        return {"apiVersion": "meta.k8s.io/v1", "kind": "PartialObjectMetadata", "metadata": safe}

    if kind != "list":
        return item(value)
    if not isinstance(value.get("items"), list) or not isinstance(value.get("metadata", {}), dict):
        raise _unreachable()
    return {"apiVersion": value["apiVersion"], "kind": expected, "items": [item(obj) for obj in value["items"]],
            "metadata": {k: v for k, v in value.get("metadata", {}).items()
                         if k in {"continue", "resourceVersion", "remainingItemCount"}}}


def _call(endpoint, connection, method, path, query, body, kind, metadata_only):
    client = http.client.HTTPSConnection(urlsplit(endpoint).hostname, context=connection.tls, timeout=10)
    try:
        accept = "text/plain" if kind == "log" else "application/json"
        if metadata_only:
            mime_kind = "PartialObjectMetadataList" if kind == "list" else "PartialObjectMetadata"
            accept = f"application/json;as={mime_kind};g=meta.k8s.io;v=v1"
        headers = {"Accept": accept, "Authorization": "Bearer " + connection.token,
                   "Accept-Encoding": "identity"}
        if body is not None:
            headers["Content-Type"] = "application/json"
        client.request(method, path + ("?" + query if query else ""), headers=headers,
                       body=jsonlib.dumps(body).encode("utf-8") if body is not None else None)
        res = client.getresponse()
        if not 200 <= res.status < 300:
            if res.status in {400, 401, 403, 404, 405, 406, 409, 410, 413, 422, 429, 503, 504}:
                raise HTTPException(res.status, f"Kubernetes API returned HTTP {res.status}.")
            # Never follow a redirect with the bearer credential.
            raise _unreachable()
        maximum = _LOG_BYTES if kind == "log" else _JSON_BYTES
        data = res.read(maximum + 1)
        if len(data) > maximum:
            raise HTTPException(413, "Kubernetes response exceeds the limit; request a smaller page or log tail.")
        if kind == "log":
            return data.decode("utf-8", errors="replace")
        result = jsonlib.loads(data)
        return _metadata(result, kind) if metadata_only else result
    except (TimeoutError, socket.timeout):
        raise HTTPException(504, "The Kubernetes API timed out.") from None
    except (ValueError, OSError, http.client.HTTPException, RecursionError):
        raise _unreachable() from None
    finally:
        client.close()


class ClusterAccess:
    def __init__(self, binding: _Binding, expires_at: int):
        self._binding = binding
        self.subject, self.issuer, self.principal_id = binding.subject, binding.issuer, binding.principal_id
        self.cluster_arn, self.namespace = binding.cluster_arn, binding.namespace
        self.endpoint, self.ca_sha256 = binding.endpoint, binding.ca_sha256
        self.expires_at = expires_at
        self._lock = asyncio.Lock()
        self._connection: Optional[_Connection] = None

    def _check_current(self):
        _live(self.expires_at)
        if _lookup(self.subject, self.cluster_arn) != self._binding:
            raise _denied()

    async def api_request(self, method, path, *, params=None, json=None, metadata_only=False) -> Any:
        _live(self.expires_at)
        if method == "POST" and path == _SSAR and not metadata_only:
            kind, body = "ssar", _ssar(json, self.namespace)
        elif json is None:
            kind, body = _route(method, path, self.namespace, metadata_only), None
        else:
            raise _denied()
        query = _query(params, kind)
        await asyncio.to_thread(self._check_current)
        async with self._lock:
            if self._connection is None or self._connection.expires_at <= time.time():
                self._connection = await asyncio.to_thread(_connect, self._binding)
            connection = self._connection
        await asyncio.to_thread(self._check_current)
        result = await asyncio.to_thread(_call, self.endpoint, connection, method, path, query,
                                         body, kind, metadata_only)
        await asyncio.to_thread(self._check_current)
        return result


async def resume_cluster_access(subject: str, account_id: str, region: str, cluster_name: str,
                                expires_at: int) -> ClusterAccess:
    """Internal use only, after validating a live, owned, persisted toolbox session."""
    _live(expires_at)
    binding = await asyncio.to_thread(_lookup, subject, _target_arn(account_id, region, cluster_name))
    if binding.issuer == EMAIL_ISSUER:
        if not os.getenv("SMTP_HOST", "").strip() or \
                await asyncio.to_thread(_email_record_created_at, binding.principal_id) != binding.created_at:
            raise _denied()
    elif not auth.auth0_verifier or not auth.get_configured_auth0_domain() or binding.issuer != f"https://{auth.get_configured_auth0_domain()}/":
        raise _denied()
    return ClusterAccess(binding, expires_at)


async def get_cluster_access(request: Request, account_id: str, region: str, cluster_name: str):
    arn = _target_arn(account_id, region, cluster_name)
    if os.environ.get("TESSERAK_CLUSTER_ACCESS_FILE"):
        principal = await _verified_principal(request)
        binding = await asyncio.to_thread(_lookup, principal.subject, arn)
        _live(principal.expires_at)
        return ClusterAccess(binding, principal.expires_at)
    return await get_connector_cluster_access(request, account_id, region, cluster_name)


# --- Native Tesserak AWS IAM Connector Mode (when TESSERAK_CLUSTER_ACCESS_FILE is unset) ---

_CONNECTOR_MANAGER = ConnectionManager(storage_path="connections")
_CONNECTOR_STATE = StateManager(base_path="cluster_states")
_DESCRIBE_CACHE: dict[tuple[str, str, str, str], tuple[float, dict]] = {}
_DESCRIBE_TTL = 45.0
_FLEET_CACHE: dict[str, tuple[float, list[dict]]] = {}
_FLEET_MEMORY_TTL = 60.0
_FLEET_DB_TTL = 600.0
_FLEET_REVALIDATE_TASKS: dict[str, asyncio.Task] = {}
_CONNECTOR_HTTP_CLIENTS: "OrderedDict[tuple[int, str, str], httpx.AsyncClient]" = OrderedDict()
_CONNECTOR_MAX_CLIENTS = 24
_CONNECTOR_JSON_BYTES = 16 * 1024 * 1024
_CONNECTOR_LOG_BYTES = 512 * 1024
_EKS_BOTO_CONFIG = Config(connect_timeout=4, read_timeout=10, retries={"max_attempts": 1})


def _supports_org_id(fn: Any) -> bool:
    target = getattr(fn, "side_effect", None) or fn
    try:
        sig = inspect.signature(target)
        return "org_id" in sig.parameters or any(
            p.kind == inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values()
        )
    except (TypeError, ValueError):
        return False


def invalidate_connector_fleet_cache(
    user_email: Optional[str] = None,
    org_id: Optional[str] = None,
) -> None:
    """Clear in-memory and DB-backed connector fleet discovery cache."""
    clean = normalize_email(user_email) if user_email else None
    clean_org = org_id.strip() if org_id else None
    if not clean and not clean_org:
        _FLEET_CACHE.clear()
        return
    for scope in [s for s in (clean_org, clean) if s]:
        _FLEET_CACHE.pop(scope, None)
        cache_key = f"k8s_fleet::{scope}"
        try:
            with get_db().session_scope() as session:
                row = session.get(MetadataCacheRecord, cache_key)
                if row:
                    session.delete(row)
        except Exception:
            pass


async def _connector_identity(request: Request) -> tuple[str, int, str]:
    """Authenticate caller via Tesserak session (Auth0 JWT, Email token, or local workspace header)."""
    claims = await auth.require_auth_if_configured(request)
    auth_header = request.headers.get("authorization", "")
    token = auth_header.split(" ", 1)[1].strip() if auth_header.lower().startswith("bearer ") else ""
    claim_email = ""
    claim_sub = ""
    if isinstance(claims, Mapping):
        raw_claim_email = claims.get("email") or ""
        if isinstance(raw_claim_email, str):
            claim_email = raw_claim_email.strip().lower()
        raw_claim_sub = claims.get("sub") or ""
        if isinstance(raw_claim_sub, str):
            claim_sub = raw_claim_sub.strip().lower()
    if token.startswith("tesserak.") and (claim_email or claim_sub):
        user_email = claim_email or claim_sub
    elif claim_email:
        # Verified Auth0 / JWT email claim cannot be overridden by X-User-Email
        user_email = claim_email
    elif claim_sub:
        import org_context

        linked_email: Optional[str] = None
        lookup_fn = getattr(org_context, "lookup_linked_email_for_subject", None)
        if callable(lookup_fn):
            try:
                db_mgr = get_db()
                linked_email = await asyncio.to_thread(lookup_fn, db_mgr, claim_sub)
            except (RuntimeError, SQLAlchemyError) as exc:
                logger.warning(
                    "Skipping linked email lookup for %s: %s",
                    claim_sub,
                    exc,
                )
        user_email = linked_email or claim_sub
    elif auth.is_dev_header_auth_enabled():
        user_email = (request.headers.get("x-user-email") or "").strip().lower()
    else:
        user_email = ""
    if not user_email:
        raise _unauthorized()
    if not token.startswith("tesserak.") and claim_sub and claim_email:
        import org_context

        reconcile_fn = getattr(org_context, "reconcile_legacy_sub_identity", None)
        link_fn = getattr(org_context, "record_verified_subject_link", None)
        clean_claim_email = normalize_email(claim_email)
        claim_issuer = str(claims.get("iss") or "").strip() if isinstance(claims, Mapping) else ""
        raw_iat = claims.get("iat") if isinstance(claims, Mapping) else None
        has_iat = isinstance(raw_iat, (int, float))
        verified_at = float(raw_iat) if has_iat else time.time()
        try:
            db_mgr = get_db()
            if "|" in claim_sub and callable(reconcile_fn):
                if has_iat:
                    await asyncio.to_thread(
                        reconcile_fn,
                        db_mgr,
                        claim_sub,
                        clean_claim_email,
                        verified_at,
                    )
                else:
                    await asyncio.to_thread(
                        reconcile_fn,
                        db_mgr,
                        claim_sub,
                        clean_claim_email,
                    )
            if callable(link_fn):
                await asyncio.to_thread(
                    link_fn,
                    db_mgr,
                    claim_sub,
                    clean_claim_email,
                    claim_issuer,
                    verified_at,
                )
        except (RuntimeError, SQLAlchemyError) as exc:
            logger.warning(
                "Skipping legacy sub reconciliation for %s: %s",
                claim_sub,
                exc,
            )
    user_email = normalize_email(user_email)
    exp = claims.get("exp") if isinstance(claims, Mapping) and isinstance(claims.get("exp"), int) else int(time.time()) + 3600
    issuer = str(claims.get("iss") or "urn:tesserak:connector") if isinstance(claims, Mapping) else "urn:tesserak:connector"
    return user_email, exp, issuer


async def _resolve_connector_org_id(request: Request, user_email: str) -> Optional[str]:
    clean_email = normalize_email(user_email)
    requested_org_id = (request.headers.get("x-org-id") or "").strip()
    db_mgr = get_db()

    def _resolve_sync() -> str:
        with db_mgr.session_scope() as session:
            if requested_org_id:
                row = (
                    session.query(OrgMembershipRecord)
                    .filter(
                        OrgMembershipRecord.org_id == requested_org_id,
                        OrgMembershipRecord.user_email == clean_email,
                    )
                    .first()
                )
                if not row:
                    raise HTTPException(403, "Not a member of the requested organization.")
                return requested_org_id
            org = ensure_user_workspace(clean_email, db=db_mgr, session=session)
            import org_context

            resolve_default_fn = getattr(org_context, "_resolve_user_default_org_id", None)
            if callable(resolve_default_fn):
                rows = (
                    session.query(OrgMembershipRecord, OrganizationRecord)
                    .join(OrganizationRecord, OrgMembershipRecord.org_id == OrganizationRecord.id)
                    .filter(OrgMembershipRecord.user_email == clean_email)
                    .order_by(OrgMembershipRecord.joined_at.asc(), OrganizationRecord.created_at.asc())
                    .all()
                )
                if rows:
                    return resolve_default_fn(session, clean_email, rows)
            return org.id

    return await asyncio.to_thread(_resolve_sync)


def _connector_identity_key(connection: Any) -> str:
    conn_id = str(getattr(connection, "id", "") or "").strip()
    auth_method = str(getattr(connection, "authMethod", "access_key") or "access_key").strip()
    role_arn = str(getattr(connection, "roleArn", None) or "").strip()
    ak = str(getattr(connection, "accessKey", "") or "").strip()
    acct = str(getattr(connection, "accountId", None) or "").strip()
    if conn_id or role_arn or auth_method != "access_key":
        return "|".join((conn_id, auth_method, role_arn, ak or acct))
    return ak


def _resolve_connector_credentials(connection: Any, region: str):
    return resolve_connection_credentials_sync(
        connection,
        region=region,
        connection_manager=_CONNECTOR_MANAGER,
        allow_raw_fallback=True,
    )


def _describe_eks_cluster_cached(
    connection: Any, account_id: str, region: str, cluster_name: str, refresh: bool = False
) -> dict:
    key = (_connector_identity_key(connection), account_id, region, cluster_name)
    now = time.monotonic()
    cached = _DESCRIBE_CACHE.get(key)
    if cached and cached[0] > now and not refresh:
        return cached[1]
    creds = _resolve_connector_credentials(connection, region)
    eks = get_boto_client(
        "eks",
        access_key=creds.access_key,
        secret_key=creds.secret_key,
        session_token=creds.session_token,
        region=creds.region or region,
        config=_EKS_BOTO_CONFIG,
    )
    try:
        info = eks.describe_cluster(name=cluster_name)["cluster"]
    except ClientError as exc:
        code = exc.response.get("ResponseMetadata", {}).get("HTTPStatusCode")
        detail = exc.response.get("Error", {}).get("Message") or "Unable to describe EKS cluster."
        raise HTTPException(code if code in (400, 403, 404) else 502, detail) from None
    _DESCRIBE_CACHE[key] = (now + _DESCRIBE_TTL, info)
    return info


async def _list_connector_clusters(
    user_email: str,
    *,
    refresh: bool = False,
    org_id: Optional[str] = None,
) -> list[dict]:
    clean_email = normalize_email(user_email)
    clean_org = org_id.strip() if org_id else None
    cache_scope = clean_org or clean_email
    now_mono = time.monotonic()
    if not refresh:
        mem = _FLEET_CACHE.get(cache_scope)
        if mem and mem[0] > now_mono:
            return mem[1]
        db_key = f"k8s_fleet::{cache_scope}"
        try:
            with get_db().session_scope() as session:
                row = session.get(MetadataCacheRecord, db_key)
                if row and isinstance(row.payload_json, dict):
                    cached_at = float(row.payload_json.get("ts") or 0)
                    age = time.time() - cached_at
                    items = row.payload_json.get("clusters")
                    if isinstance(items, list) and age < _FLEET_DB_TTL:
                        _FLEET_CACHE[cache_scope] = (now_mono + _FLEET_MEMORY_TTL, items)
                        if age >= _FLEET_MEMORY_TTL and cache_scope not in _FLEET_REVALIDATE_TASKS:
                            async def _bg_refresh_fleet(em: str = clean_email, oid: Optional[str] = clean_org, sc: str = cache_scope) -> None:
                                try:
                                    await _list_connector_clusters(em, refresh=True, org_id=oid)
                                except Exception:
                                    pass
                                finally:
                                    _FLEET_REVALIDATE_TASKS.pop(sc, None)
                            _FLEET_REVALIDATE_TASKS[cache_scope] = asyncio.create_task(_bg_refresh_fleet())
                        return items
        except Exception:
            pass

    if clean_org is not None and _supports_org_id(_CONNECTOR_MANAGER.list_connections):
        connections = await _CONNECTOR_MANAGER.list_connections(clean_email, org_id=clean_org)
    else:
        connections = await _CONNECTOR_MANAGER.list_connections(clean_email)
    valid: dict[str, tuple[Any, set[str]]] = {}
    for conn in connections:
        ok, _, acct = await _CONNECTOR_MANAGER.test_connection(conn, use_cache=not refresh)
        if ok and acct:
            entry = valid.setdefault(acct, (conn, set()))
            if conn.region:
                entry[1].add(conn.region)

    # Also include regions recorded in local cluster states for multi-region discovery.
    if clean_org is not None and _supports_org_id(_CONNECTOR_STATE.list_user_clusters):
        cluster_names = await asyncio.to_thread(_CONNECTOR_STATE.list_user_clusters, clean_email, org_id=clean_org)
    else:
        cluster_names = await asyncio.to_thread(_CONNECTOR_STATE.list_user_clusters, clean_email)
    for cname in cluster_names:
        if clean_org is not None and _supports_org_id(_CONNECTOR_STATE.get_cluster_state):
            rec = await asyncio.to_thread(_CONNECTOR_STATE.get_cluster_state, clean_email, cname, org_id=clean_org)
        else:
            rec = await asyncio.to_thread(_CONNECTOR_STATE.get_cluster_state, clean_email, cname)
        st = (rec or {}).get("state") if isinstance(rec, dict) else {}
        if isinstance(st, dict):
            acct = str(st.get("accountId") or "").strip()
            reg = str(st.get("region") or "").strip()
            if acct in valid and reg:
                valid[acct][1].add(reg)

    if not valid:
        return []

    def _scan_region(account_id: str, conn: Any, reg: str) -> list[dict]:
        creds = _resolve_connector_credentials(conn, reg)
        eks = get_boto_client(
            "eks",
            access_key=creds.access_key,
            secret_key=creds.secret_key,
            session_token=creds.session_token,
            region=creds.region or reg,
            config=_EKS_BOTO_CONFIG,
        )
        rows = []
        try:
            names = eks.list_clusters().get("clusters", [])
            for cname in names:
                try:
                    info = _describe_eks_cluster_cached(conn, account_id, reg, cname)
                    rows.append({
                        "accountId": account_id,
                        "region": reg,
                        "name": cname,
                        "accessMode": "admin",
                        "namespace": None,
                        "status": info.get("status", "UNKNOWN"),
                        "version": info.get("version", ""),
                        "endpoint": info.get("endpoint", ""),
                        "createdAt": info.get("createdAt").isoformat() if hasattr(info.get("createdAt"), "isoformat") else str(info.get("createdAt") or ""),
                    })
                except Exception:
                    rows.append({
                        "accountId": account_id,
                        "region": reg,
                        "name": cname,
                        "accessMode": "admin",
                        "namespace": None,
                        "status": "UNKNOWN",
                        "version": "",
                    })
        except Exception:
            pass
        return rows

    tasks = [
        asyncio.to_thread(_scan_region, acct, conn, reg)
        for acct, (conn, regions) in valid.items()
        for reg in sorted(regions or {"us-east-1"})
    ]
    batches = await asyncio.gather(*tasks, return_exceptions=True)
    discovered = []
    seen = set()
    for batch in batches:
        if isinstance(batch, list):
            for item in batch:
                key = (item["accountId"], item["region"], item["name"])
                if key not in seen:
                    seen.add(key)
                    discovered.append(item)
    discovered.sort(key=lambda r: (r["name"], r["accountId"], r["region"]))
    _FLEET_CACHE[cache_scope] = (time.monotonic() + _FLEET_MEMORY_TTL, discovered)
    try:
        db_key = f"k8s_fleet::{cache_scope}"
        payload = {"ts": time.time(), "clusters": discovered}
        now_iso = datetime.now(timezone.utc).isoformat()
        with get_db().session_scope() as session:
            existing = session.get(MetadataCacheRecord, db_key)
            if existing:
                existing.payload_json = payload
                existing.updated_at = now_iso
            else:
                session.add(MetadataCacheRecord(cache_key=db_key, payload_json=payload, updated_at=now_iso))
    except Exception:
        pass
    return discovered


def _build_connector_connection(connection: Any, region: str, cluster_name: str, endpoint: str, ca_b64: str) -> _Connection:
    ca_pem = base64.b64decode(ca_b64, validate=True).decode("ascii")
    der = ssl.PEM_cert_to_DER_cert(ca_pem)
    tls = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    tls.minimum_version = ssl.TLSVersion.TLSv1_2
    tls.load_verify_locations(cadata=der)
    creds = _resolve_connector_credentials(connection, region)
    regional_sts = f"https://sts.{region}.amazonaws.com"
    req = AWSRequest(
        method="GET",
        url=regional_sts + "/?Action=GetCallerIdentity&Version=2011-06-15",
        headers={"x-k8s-aws-id": cluster_name},
    )
    SigV4QueryAuth(
        Credentials(creds.access_key, creds.secret_key, creds.session_token),
        "sts",
        region,
        expires=60,
    ).add_auth(req)
    signed = base64.urlsafe_b64encode(req.url.encode("ascii")).rstrip(b"=").decode("ascii")
    token_expiry = time.time() + 50
    if creds.expires_at is not None:
        token_expiry = min(token_expiry, creds.expires_at)
    return _Connection(tls, "k8s-aws-v1." + signed, token_expiry)


def _get_pooled_eks_client(endpoint: str, ca_sha256: str, tls: ssl.SSLContext) -> httpx.AsyncClient:
    loop = asyncio.get_running_loop()
    key = (id(loop), endpoint, ca_sha256)
    client = _CONNECTOR_HTTP_CLIENTS.get(key)
    if client is not None and not client.is_closed:
        _CONNECTOR_HTTP_CLIENTS.move_to_end(key)
        return client
    client = httpx.AsyncClient(
        verify=tls,
        timeout=httpx.Timeout(15.0, connect=5.0),
        limits=httpx.Limits(max_connections=32, max_keepalive_connections=16, keepalive_expiry=60.0),
    )
    _CONNECTOR_HTTP_CLIENTS[key] = client
    _CONNECTOR_HTTP_CLIENTS.move_to_end(key)
    while len(_CONNECTOR_HTTP_CLIENTS) > _CONNECTOR_MAX_CLIENTS:
        _, evicted = _CONNECTOR_HTTP_CLIENTS.popitem(last=False)
        try:
            loop.create_task(evicted.aclose())
        except Exception:
            pass
    return client


def _build_k8s_target_url(endpoint: str, path: str, query: str = "") -> str:
    """Validate and construct an in-origin Kubernetes API target URL to prevent SSRF and path traversal."""
    if (
        not isinstance(path, str)
        or not path.startswith("/")
        or path.startswith("//")
        or any(ch in path for ch in ("\x00", "\\", "@", " ", "\r", "\n", "\t"))
    ):
        raise HTTPException(422, "Invalid Kubernetes API path.")
    segments = [seg for seg in path.split("/") if seg]
    if any(seg in (".", "..") for seg in segments):
        raise HTTPException(422, "Invalid Kubernetes API path.")
    base_parts = urlsplit(endpoint.rstrip("/"))
    if base_parts.scheme != "https" or not base_parts.netloc:
        raise HTTPException(502, "Invalid Kubernetes cluster endpoint.")
    target = endpoint.rstrip("/") + path + ("?" + query if query else "")
    target_parts = urlsplit(target)
    if target_parts.scheme != base_parts.scheme or target_parts.netloc != base_parts.netloc:
        raise HTTPException(422, "Invalid Kubernetes API target URL.")
    return target


async def _connector_call_async(
    endpoint: str,
    ca_sha256: str,
    conn_ctx: _Connection,
    method: str,
    path: str,
    query: str,
    body: Any,
    *,
    is_log: bool = False,
    content_type: str = "application/json",
    raw_body: Optional[bytes] = None,
) -> Any:
    client = _get_pooled_eks_client(endpoint, ca_sha256, conn_ctx.tls)
    headers = {
        "Accept": "text/plain" if is_log else "application/json",
        "Authorization": "Bearer " + conn_ctx.token,
        "Accept-Encoding": "identity",
    }
    payload_bytes: Optional[bytes] = None
    if raw_body is not None:
        payload_bytes = raw_body
        headers["Content-Type"] = content_type
    elif body is not None:
        payload_bytes = jsonlib.dumps(body).encode("utf-8")
        headers["Content-Type"] = content_type

    target = _build_k8s_target_url(endpoint, path, query)
    maximum = _CONNECTOR_LOG_BYTES if is_log else _CONNECTOR_JSON_BYTES
    try:
        async with client.stream(method, target, headers=headers, content=payload_bytes) as res:
            chunks = []
            total = 0
            async for chunk in res.aiter_bytes():
                total += len(chunk)
                if total > maximum:
                    raise HTTPException(413, "Kubernetes response exceeds size limit.")
                chunks.append(chunk)
            data = b"".join(chunks)
            status = res.status_code
    except HTTPException:
        raise
    except httpx.TimeoutException:
        raise HTTPException(504, "The Kubernetes API timed out.") from None
    except httpx.HTTPError as exc:
        raise HTTPException(502, f"Unable to reach Kubernetes cluster API: {exc}") from None

    if not 200 <= status < 300:
        raise HTTPException(
            status if status in {400, 401, 403, 404, 405, 409, 410, 413, 415, 422, 429, 503, 504} else 502,
            _k8s_error_detail(status, data),
        )
    if is_log:
        return data.decode("utf-8", errors="replace")
    return jsonlib.loads(data) if data else {}


def _connector_call(
    endpoint: str,
    conn_ctx: _Connection,
    method: str,
    path: str,
    query: str,
    body: Any,
    *,
    is_log: bool = False,
    content_type: str = "application/json",
    raw_body: Optional[bytes] = None,
) -> Any:
    parsed = urlsplit(endpoint)
    client = http.client.HTTPSConnection(parsed.hostname, port=parsed.port or 443, context=conn_ctx.tls, timeout=15)
    try:
        headers = {
            "Accept": "text/plain" if is_log else "application/json",
            "Authorization": "Bearer " + conn_ctx.token,
            "Accept-Encoding": "identity",
        }
        payload_bytes: Optional[bytes] = None
        if raw_body is not None:
            payload_bytes = raw_body
            headers["Content-Type"] = content_type
        elif body is not None:
            payload_bytes = jsonlib.dumps(body).encode("utf-8")
            headers["Content-Type"] = content_type

        target_path = parsed.path.rstrip("/") + path + ("?" + query if query else "")
        client.request(method, target_path, headers=headers, body=payload_bytes)
        res = client.getresponse()
        maximum = _CONNECTOR_LOG_BYTES if is_log else _CONNECTOR_JSON_BYTES
        data = res.read(maximum + 1)
        if len(data) > maximum:
            raise HTTPException(413, "Kubernetes response exceeds size limit.")
        if not 200 <= res.status < 300:
            raise HTTPException(
                res.status if res.status in {400, 401, 403, 404, 405, 409, 410, 413, 415, 422, 429, 503, 504} else 502,
                _k8s_error_detail(res.status, data),
            )
        if is_log:
            return data.decode("utf-8", errors="replace")
        return jsonlib.loads(data) if data else {}
    except (TimeoutError, socket.timeout):
        raise HTTPException(504, "The Kubernetes API timed out.") from None
    except HTTPException:
        raise
    except (ValueError, OSError, http.client.HTTPException, RecursionError) as exc:
        raise HTTPException(502, f"Unable to reach Kubernetes cluster API: {exc}") from None
    finally:
        client.close()


class ConnectorClusterAccess:
    """Cluster access backed by the authenticated user's saved AWS IAM connector."""

    mode = "connector"
    requires_ssar = False

    def __init__(
        self,
        user_email: str,
        issuer: str,
        account_id: str,
        region: str,
        cluster_name: str,
        cluster_info: dict,
        connection: Any,
        expires_at: int,
        org_id: Optional[str] = None,
        effective_permissions: Optional[Any] = None,
    ):
        self.user_email = user_email
        self.org_id = org_id
        self.effective_permissions = effective_permissions
        self.subject = hashlib.sha256(f"{issuer}:{user_email}".encode("utf-8")).hexdigest()
        self.issuer = issuer
        self.principal_id = user_email
        self.account_id = account_id
        self.region = region
        self.cluster_name = cluster_name
        self.cluster_arn = str(cluster_info.get("arn") or _target_arn(account_id, region, cluster_name))
        self.namespace = None
        self.endpoint = str(cluster_info.get("endpoint") or "")
        ca_b64 = str((cluster_info.get("certificateAuthority") or {}).get("data") or "")
        self.ca_b64 = ca_b64
        der = ssl.PEM_cert_to_DER_cert(base64.b64decode(ca_b64, validate=True).decode("ascii"))
        self.ca_sha256 = hashlib.sha256(der).hexdigest()
        self.cluster_version = str(cluster_info.get("version") or "")
        self.cluster_status = str(cluster_info.get("status") or "UNKNOWN")
        self.connection = connection
        self.expires_at = expires_at
        self._lock = asyncio.Lock()
        self._conn_ctx: Optional[_Connection] = None

    async def eks_connection(self) -> _Connection:
        async with self._lock:
            if self._conn_ctx is None or self._conn_ctx.expires_at <= time.time():
                self._conn_ctx = await asyncio.to_thread(
                    _build_connector_connection,
                    self.connection,
                    self.region,
                    self.cluster_name,
                    self.endpoint,
                    self.ca_b64,
                )
            return self._conn_ctx

    async def api_request(
        self,
        method: str,
        path: str,
        *,
        params=None,
        json=None,
        metadata_only: bool = False,
        content_type: str = "application/json",
        raw_body: Optional[bytes] = None,
    ) -> Any:
        upper = method.upper()
        if upper not in {"GET", "POST", "PUT", "PATCH", "DELETE"}:
            raise _denied()
        if not isinstance(path, str) or not path.startswith("/") or ".." in path.split("/") or "\x00" in path:
            raise _denied()
        is_log = upper == "GET" and path.startswith("/api/v1/") and path.endswith("/log")
        query = urlencode({k: v for k, v in (params or {}).items() if v is not None}) if params else ""
        conn_ctx = await self.eks_connection()
        return await _connector_call_async(
            self.endpoint,
            self.ca_sha256,
            conn_ctx,
            upper,
            path,
            query,
            json,
            is_log=is_log,
            content_type=content_type,
            raw_body=raw_body,
        )

    @asynccontextmanager
    async def stream_log(self, path: str, *, params: Optional[dict] = None):
        if not isinstance(path, str) or not path.startswith("/") or ".." in path.split("/") or "\x00" in path:
            raise _denied()
        query = urlencode({k: v for k, v in (params or {}).items() if v is not None}) if params else ""
        conn_ctx = await self.eks_connection()
        headers = {
            "Accept": "text/plain",
            "Authorization": "Bearer " + conn_ctx.token,
            "Accept-Encoding": "identity",
        }
        target = _build_k8s_target_url(self.endpoint, path, query)
        timeout = httpx.Timeout(connect=5.0, read=None, write=10.0, pool=5.0)
        try:
            async with httpx.AsyncClient(verify=conn_ctx.tls, timeout=timeout) as client:
                async with client.stream("GET", target, headers=headers) as res:
                    if not 200 <= res.status_code < 300:
                        err_bytes = (await res.aread())[:65536]
                        code = (
                            res.status_code
                            if res.status_code in {400, 401, 403, 404, 405, 409, 410, 413, 415, 422, 429, 502, 503, 504}
                            else 502
                        )
                        raise HTTPException(code, _k8s_error_detail(res.status_code, err_bytes))

                    async def _iter_lines():
                        try:
                            async for line in res.aiter_lines():
                                yield line
                        except httpx.TimeoutException:
                            raise HTTPException(504, "The Kubernetes API log stream timed out.") from None
                        except httpx.HTTPError as exc:
                            raise HTTPException(502, f"Unable to stream from Kubernetes cluster API: {exc}") from None

                    yield _iter_lines()
        except HTTPException:
            raise
        except httpx.TimeoutException:
            raise HTTPException(504, "The Kubernetes API timed out.") from None
        except httpx.HTTPError as exc:
            raise HTTPException(502, f"Unable to reach Kubernetes cluster API: {exc}") from None


async def get_connector_cluster_access(
    request: Request,
    account_id: str,
    region: str,
    cluster_name: str,
) -> ConnectorClusterAccess:
    _target_arn(account_id, region, cluster_name)
    user_email, exp, issuer = await _connector_identity(request)
    org_id = await _resolve_connector_org_id(request, user_email)
    return await build_connector_cluster_access(
        user_email,
        issuer,
        account_id,
        region,
        cluster_name,
        exp,
        org_id=org_id,
    )


async def build_connector_cluster_access(
    user_email: str,
    issuer: str,
    account_id: str,
    region: str,
    cluster_name: str,
    expires_at: Optional[int] = None,
    org_id: Optional[str] = None,
) -> ConnectorClusterAccess:
    if org_id is not None and _supports_org_id(_CONNECTOR_MANAGER.get_connection_for_account):
        conn = await _CONNECTOR_MANAGER.get_connection_for_account(user_email, account_id, org_id=org_id)
    else:
        conn = await _CONNECTOR_MANAGER.get_connection_for_account(user_email, account_id)
    if not conn:
        raise HTTPException(403, f"No verified AWS IAM connector found for account {account_id}.")
    info = await asyncio.to_thread(_describe_eks_cluster_cached, conn, account_id, region, cluster_name)
    if not info.get("endpoint") or not (info.get("certificateAuthority") or {}).get("data"):
        raise HTTPException(409, f"Cluster '{cluster_name}' endpoint is not active yet (status: {info.get('status')}).")
    # Fail closed: every downstream RBAC guard is `if effective_permissions is not None`, so a
    # missing workspace/operator identity must never degrade into unscoped connector-role access.
    # Check the raw values first: normalize_email() silently substitutes a guest identity.
    if not (org_id or "").strip() or not (user_email or "").strip():
        raise HTTPException(403, "Cluster access requires a resolved workspace and a verified operator identity.")
    clean_org = (org_id or "").strip()
    clean_email = normalize_email(user_email)
    try:
        effective_permissions = await asyncio.to_thread(
            resolve_effective_permissions, clean_org, clean_email, db=get_db()
        )
    except Exception as exc:
        raise HTTPException(503, "RBAC policy resolution unavailable.") from exc
    return ConnectorClusterAccess(
        user_email=clean_email,
        issuer=issuer,
        account_id=account_id,
        region=region,
        cluster_name=cluster_name,
        cluster_info=info,
        connection=conn,
        expires_at=expires_at or int(time.time()) + 3600,
        org_id=clean_org,
        effective_permissions=effective_permissions,
    )


# --- EKS Access Entry provisioning for clusters created outside Tesserak ---

_EKS_POLICY_PREFIX = "arn:aws:eks::aws:cluster-access-policy/"
EKS_ACCESS_POLICY_LEVELS = {
    # Least privilege default: enough for Cluster Health and the Resource Browser.
    "view": _EKS_POLICY_PREFIX + "AmazonEKSViewPolicy",
    "admin": _EKS_POLICY_PREFIX + "AmazonEKSAdminPolicy",
    # Required by the Cluster Terminal, which creates a ServiceAccount,
    # ClusterRole/ClusterRoleBinding and execs pods.
    "cluster_admin": _EKS_POLICY_PREFIX + "AmazonEKSClusterAdminPolicy",
}
EKS_ACCESS_POLICY_DESCRIPTIONS = {
    "view": "Read-only: describe nodes, pods, events and logs.",
    "admin": "Read/write Kubernetes objects, excluding cluster administration.",
    "cluster_admin": "Full cluster control, required by the Cluster Terminal.",
}
EKS_ACCESS_SCOPE_TYPE = "cluster"
_EKS_SUPPORTED_AUTH_MODES = ("API", "API_AND_CONFIG_MAP")
# Reverse map, so a live `list_associated_access_policies` result can be reported as the
# tier it corresponds to instead of a bare ARN the owner has to decode by hand.
_EKS_POLICY_LEVEL_BY_ARN = {arn: level for level, arn in EKS_ACCESS_POLICY_LEVELS.items()}
# A connector is free to hold narrower IAM rights than the read it is asked for; those
# codes mean "tier unknown", never "no access entry".
_EKS_ACCESS_READ_DENIED_CODES = ("AccessDeniedException", "ForbiddenException", "UnauthorizedException")
_IAM_USER_ARN_RE = re.compile(r"^arn:aws[a-z\-]*:iam::[0-9]{12}:user/", re.IGNORECASE)


def eks_access_policy_levels() -> dict:
    """Public descriptor for the selectable grant tiers."""
    return {
        level: {"policyArn": arn, "description": EKS_ACCESS_POLICY_DESCRIPTIONS[level]}
        for level, arn in EKS_ACCESS_POLICY_LEVELS.items()
    }


def _resolve_principal_arn(connection: Any) -> str:
    """Resolve the IAM principal the connector authenticates the EKS API as."""
    raw_role_arn = getattr(connection, "roleArn", None)
    if not isinstance(raw_role_arn, str) or not raw_role_arn.strip():
        raw_role_arn = getattr(connection, "role_arn", None)
    role_arn = raw_role_arn.strip() if isinstance(raw_role_arn, str) else ""
    if role_arn:
        return normalize_principal_arn(role_arn) or ""
    raw_auth_method = getattr(connection, "authMethod", None)
    if not isinstance(raw_auth_method, str) or not raw_auth_method.strip():
        raw_auth_method = getattr(connection, "auth_method", None)
    auth_method = raw_auth_method.strip() if isinstance(raw_auth_method, str) else ""
    if auth_method == "access_key":
        raw_region = getattr(connection, "region", None)
        region_val = raw_region.strip() if isinstance(raw_region, str) and raw_region.strip() else "us-east-1"
        creds = _resolve_connector_credentials(connection, region_val)
        sts = get_boto_client(
            "sts",
            access_key=creds.access_key,
            secret_key=creds.secret_key,
            session_token=creds.session_token,
            region=creds.region,
            config=_EKS_BOTO_CONFIG,
        )
        return normalize_principal_arn(str(sts.get_caller_identity().get("Arn") or "")) or ""
    raise HTTPException(
        422,
        "This connector exposes no IAM role ARN, so an EKS access entry cannot be created for it.",
    )


def _record_cluster_access_audit(
    *,
    org_id: Optional[str],
    user_email: str,
    account_id: str,
    region: str,
    cluster_name: str,
    principal_arn: str,
    action: str,
    policy_arn: str,
    scope_type: str,
    status: str,
    detail: str,
) -> None:
    """Best-effort persistence; an audit failure must never mask the real outcome."""
    try:
        with get_db().session_scope() as session:
            session.add(
                ClusterAccessAuditRecord(
                    id=uuid.uuid4().hex,
                    org_id=(org_id or "").strip() or None,
                    user_email=normalize_email(user_email),
                    account_id=account_id,
                    region=region,
                    cluster_name=cluster_name,
                    principal_arn=principal_arn,
                    action=action,
                    policy_arn=policy_arn,
                    scope_type=scope_type,
                    status=status,
                    detail=(detail or "")[:2000],
                )
            )
    except Exception:
        logger.warning("Unable to persist cluster access audit for %s", cluster_name, exc_info=True)


def _invalidate_cluster_access_caches(user_email: str, account_id: str, region: str, cluster_name: str,
                                      org_id: Optional[str]) -> None:
    """Drop cached EKS describe + fleet results so the UI sees the new mapping immediately."""
    for key in [k for k in list(_DESCRIBE_CACHE) if k[1] == account_id and k[2] == region and k[3] == cluster_name]:
        _DESCRIBE_CACHE.pop(key, None)
    invalidate_connector_fleet_cache(user_email, org_id=org_id)


def _aws_auth_snippet(cluster_name: str, role_arn: str) -> str:
    return (
        "- rolearn: " + role_arn + "\n"
        "  username: tesserak-connector\n"
        "  groups:\n"
        "    - system:masters"
    )


def _eksctl_command(cluster_name: str, region: str, role_arn: str) -> str:
    return (
        "eksctl create iamidentitymapping --cluster " + cluster_name +
        " --region " + region +
        " --arn " + role_arn +
        " --username tesserak-connector --group system:masters"
    )


def _eks_client_for(connection: Any, region: str) -> Any:
    creds = _resolve_connector_credentials(connection, region)
    return get_boto_client(
        "eks",
        access_key=creds.access_key,
        secret_key=creds.secret_key,
        session_token=creds.session_token,
        region=creds.region or region,
        config=_EKS_BOTO_CONFIG,
    )


def _is_conflict(exc: Any) -> bool:
    """True only for AWS 'already in this state' errors that make a mutation idempotent."""
    code = str(getattr(exc, "response", {}).get("Error", {}).get("Code", "") or "")
    return code in {"ResourceInUseException", "ConflictException", "AlreadyExistsException"}


async def _resolve_grant_context(
    user_email: str,
    account_id: str,
    region: str,
    cluster_name: str,
    org_id: Optional[str],
) -> tuple[Any, str, dict]:
    """Resolve the connector, its IAM principal and the cluster's authentication mode."""
    clean_email = normalize_email(user_email)
    if os.environ.get("TESSERAK_CLUSTER_ACCESS_FILE"):
        raise HTTPException(403, "Cluster access provisioning is unavailable in delegated read-only mode.")
    if org_id is not None and _supports_org_id(_CONNECTOR_MANAGER.get_connection_for_account):
        conn = await _CONNECTOR_MANAGER.get_connection_for_account(clean_email, account_id, org_id=org_id)
    else:
        conn = await _CONNECTOR_MANAGER.get_connection_for_account(clean_email, account_id)
    if not conn:
        raise HTTPException(403, f"No verified AWS IAM connector found for account {account_id}.")
    principal_arn = _resolve_principal_arn(conn)
    if not principal_arn:
        raise HTTPException(422, "Unable to resolve the IAM principal used by this connector.")
    if _IAM_USER_ARN_RE.match(principal_arn):
        raise HTTPException(
            422,
            "EKS access entries require an IAM role ARN. This connector authenticates as an IAM user, "
            "so map it in the kube-system/aws-auth ConfigMap with mapUsers instead.",
        )
    # Grant/revoke read must never trust the 45s describe cache: a stale
    # `accessConfig` would silently misjudge the cluster's authentication mode.
    info = await asyncio.to_thread(
        _describe_eks_cluster_cached, conn, account_id, region, cluster_name, True
    )
    auth_mode = str((info.get("accessConfig") or {}).get("authenticationMode") or "CONFIG_MAP")
    return conn, principal_arn, {"auth_mode": auth_mode, "cluster": info}


async def grant_connector_eks_access(
    user_email: str,
    account_id: str,
    region: str,
    cluster_name: str,
    policy_level: str = "view",
    org_id: Optional[str] = None,
) -> dict:
    """Create (or reuse) an EKS access entry for the workspace connector role.

    Never widens an existing grant: the requested tier replaces the tier Tesserak
    previously associated, and a failed association rolls back an entry we created.
    """
    _target_arn(account_id, region, cluster_name)
    level = (policy_level or "view").strip().lower()
    policy_arn = EKS_ACCESS_POLICY_LEVELS.get(level)
    if not policy_arn:
        raise HTTPException(422, f"Unknown access policy level '{policy_level}'.")
    conn, principal_arn, ctx = await _resolve_grant_context(user_email, account_id, region, cluster_name, org_id)
    audit = dict(
        org_id=org_id, user_email=user_email, account_id=account_id, region=region,
        cluster_name=cluster_name, principal_arn=principal_arn, action="grant",
        policy_arn=policy_arn, scope_type=EKS_ACCESS_SCOPE_TYPE,
    )
    if ctx["auth_mode"] not in _EKS_SUPPORTED_AUTH_MODES:
        _record_cluster_access_audit(
            status="failed", detail=f"Unsupported authenticationMode '{ctx['auth_mode']}'", **audit
        )
        raise HTTPException(
            409,
            {
                "message": (
                    f"Cluster '{cluster_name}' uses authenticationMode '{ctx['auth_mode']}', which does not "
                    "support EKS access entries. Map the workspace IAM role in kube-system/aws-auth instead."
                ),
                "granted": False,
                "mode": ctx["auth_mode"],
                "principalArn": principal_arn,
                "policyLevel": level,
                "eksctlCommand": _eksctl_command(cluster_name, region, principal_arn),
                "awsAuthSnippet": _aws_auth_snippet(cluster_name, principal_arn),
            },
        )
    eks = await asyncio.to_thread(_eks_client_for, conn, region)

    def _apply() -> tuple[bool, list[str]]:
        created_entry = False
        replaced: list[str] = []
        try:
            eks.create_access_entry(
                clusterName=cluster_name, principalArn=principal_arn, type="STANDARD"
            )
            created_entry = True
        except ClientError as exc:
            if not _is_conflict(exc):
                raise
        # Narrowing or tier change: drop any other policy Tesserak may have associated.
        try:
            associated = eks.list_associated_access_policies(
                clusterName=cluster_name, principalArn=principal_arn
            ).get("accessPolicies", [])
        except ClientError:
            associated = []
        for entry in associated:
            current = str(entry.get("policyArn") or "")
            if current and current != policy_arn:
                try:
                    eks.disassociate_access_policy(
                        clusterName=cluster_name, principalArn=principal_arn, policyArn=current
                    )
                    replaced.append(current)
                except ClientError:
                    pass
        try:
            eks.associate_access_policy(
                clusterName=cluster_name,
                principalArn=principal_arn,
                policyArn=policy_arn,
                accessScope={"type": EKS_ACCESS_SCOPE_TYPE},
            )
        except ClientError as exc:
            if created_entry:
                # Never leave an entry whose policy association failed.
                try:
                    eks.delete_access_entry(clusterName=cluster_name, principalArn=principal_arn)
                except ClientError:
                    logger.warning("Rollback of access entry for %s failed", principal_arn, exc_info=True)
            raise
        return created_entry, replaced

    try:
        created_entry, replaced = await asyncio.to_thread(_apply)
    except ClientError as exc:
        detail = exc.response.get("Error", {}).get("Message") or str(exc)
        _record_cluster_access_audit(status="failed", detail=detail[:2000], **audit)
        raise HTTPException(502, f"AWS EKS rejected the access grant: {detail}") from None
    _invalidate_cluster_access_caches(user_email, account_id, region, cluster_name, org_id)
    _record_cluster_access_audit(
        status="succeeded",
        detail=(
            "created access entry" if created_entry else "reused existing access entry"
        ) + (f"; replaced {', '.join(replaced)}" if replaced else ""),
        **audit,
    )
    return {
        "granted": True,
        "entryCreated": created_entry,
        "replacedPolicyArns": replaced,
        "principalArn": principal_arn,
        "policyLevel": level,
        "policyArn": policy_arn,
        "scopeType": EKS_ACCESS_SCOPE_TYPE,
        "mode": ctx["auth_mode"],
    }


async def revoke_connector_eks_access(
    user_email: str,
    account_id: str,
    region: str,
    cluster_name: str,
    org_id: Optional[str] = None,
) -> dict:
    """Remove the workspace connector role's access entry and its policy associations."""
    _target_arn(account_id, region, cluster_name)
    conn, principal_arn, _ctx = await _resolve_grant_context(user_email, account_id, region, cluster_name, org_id)
    eks = await asyncio.to_thread(_eks_client_for, conn, region)
    audit = dict(
        org_id=org_id, user_email=user_email, account_id=account_id, region=region,
        cluster_name=cluster_name, principal_arn=principal_arn, action="revoke",
        policy_arn="", scope_type=EKS_ACCESS_SCOPE_TYPE,
    )

    def _apply() -> list[str]:
        removed: list[str] = []
        try:
            associated = eks.list_associated_access_policies(
                clusterName=cluster_name, principalArn=principal_arn
            ).get("accessPolicies", [])
        except ClientError as exc:
            if getattr(exc, "response", {}).get("Error", {}).get("Code") == "ResourceNotFoundException":
                return removed
            raise
        for entry in associated:
            current = str(entry.get("policyArn") or "")
            if not current:
                continue
            eks.disassociate_access_policy(
                clusterName=cluster_name, principalArn=principal_arn, policyArn=current
            )
            removed.append(current)
        eks.delete_access_entry(clusterName=cluster_name, principalArn=principal_arn)
        return removed

    try:
        removed = await asyncio.to_thread(_apply)
    except ClientError as exc:
        code = exc.response.get("Error", {}).get("Code", "")
        if code == "ResourceNotFoundException":
            _record_cluster_access_audit(status="succeeded", detail="No access entry present", **audit)
            _invalidate_cluster_access_caches(user_email, account_id, region, cluster_name, org_id)
            return {"revoked": True, "entryCreated": False, "removedPolicyArns": [], "principalArn": principal_arn}
        detail = exc.response.get("Error", {}).get("Message") or str(exc)
        _record_cluster_access_audit(status="failed", detail=detail[:2000], **audit)
        raise HTTPException(502, f"AWS EKS rejected the access revocation: {detail}") from None
    _invalidate_cluster_access_caches(user_email, account_id, region, cluster_name, org_id)
    _record_cluster_access_audit(status="succeeded", detail=f"removed {', '.join(removed) or 'no policies'}", **audit)
    return {"revoked": True, "entryCreated": False, "removedPolicyArns": removed, "principalArn": principal_arn}


async def list_cluster_access_audit(
    account_id: str,
    region: str,
    cluster_name: str,
    org_id: Optional[str] = None,
    limit: int = 20,
) -> list[dict]:
    """Most recent Tesserak-initiated access grants/revocations for one cluster."""
    clean_org = (org_id or "").strip()

    def _read() -> list[dict]:
        with get_db().session_scope() as session:
            query = session.query(ClusterAccessAuditRecord).filter(
                ClusterAccessAuditRecord.account_id == account_id,
                ClusterAccessAuditRecord.region == region,
                ClusterAccessAuditRecord.cluster_name == cluster_name,
            )
            if clean_org:
                query = query.filter(ClusterAccessAuditRecord.org_id == clean_org)
            rows = query.order_by(ClusterAccessAuditRecord.created_at.desc()).limit(max(1, min(limit, 100))).all()
            return [
                {
                    "id": row.id,
                    "orgId": row.org_id,
                    "userEmail": row.user_email,
                    "accountId": row.account_id,
                    "region": row.region,
                    "clusterName": row.cluster_name,
                    "principalArn": row.principal_arn,
                    "action": row.action,
                    "policyArn": row.policy_arn,
                    "scopeType": row.scope_type,
                    "status": row.status,
                    "detail": row.detail,
                    "createdAt": row.created_at.isoformat() + "Z" if row.created_at else "",
                }
                for row in rows
            ]

    return await asyncio.to_thread(_read)


async def get_connector_eks_access_status(
    user_email: str,
    account_id: str,
    region: str,
    cluster_name: str,
    org_id: Optional[str] = None,
) -> dict:
    """Report the connector role's current EKS access entry without mutating anything.

    Unlike `grant_connector_eks_access`, this read backs a panel that Cluster Details
    renders on every open for a workspace owner *while access already works*, so it stays
    total rather than raising: clusters whose authentication cannot use access entries
    (`CONFIG_MAP`), IAM user principals, and deployments without provisioning rights
    answer with `available`/`supported` flags, and a connector too narrow to read its own
    access policies reports `entryExists: None` instead of failing the whole panel.
    """
    _target_arn(account_id, region, cluster_name)
    try:
        conn, principal_arn, ctx = await _resolve_grant_context(
            user_email, account_id, region, cluster_name, org_id
        )
    except HTTPException as exc:
        # 403 => nothing to provision here at all (delegated read-only deployment, or no
        # connector for the account): the panel should stay out of the way entirely.
        # 422 => a real principal problem the owner should read, e.g. an IAM user that
        # needs `mapUsers` rather than an access entry.
        unavailable = exc.status_code == 403
        return {
            "available": not unavailable,
            "supported": False,
            "reason": str(exc.detail or ""),
            "authMode": "",
            "principalArn": "",
            "entryExists": None,
            "currentLevel": None,
            "associatedPolicyArns": [],
            "levels": {} if unavailable else eks_access_policy_levels(),
            "eksctlCommand": "",
            "awsAuthSnippet": "",
        }

    auth_mode = ctx["auth_mode"]
    status = {
        "available": True,
        "supported": auth_mode in _EKS_SUPPORTED_AUTH_MODES,
        "reason": "",
        "authMode": auth_mode,
        "principalArn": principal_arn,
        "entryExists": None,
        "currentLevel": None,
        "associatedPolicyArns": [],
        "levels": eks_access_policy_levels(),
        "eksctlCommand": "",
        "awsAuthSnippet": "",
    }
    if not status["supported"]:
        # Hand back the remediation up front: an owner inspecting a CONFIG_MAP cluster
        # should not have to trigger a failed grant to learn what to run.
        status["reason"] = (
            f"Cluster '{cluster_name}' uses authenticationMode '{auth_mode}', which does not "
            "support EKS access entries. Map the workspace IAM role in kube-system/aws-auth instead."
        )
        status["eksctlCommand"] = _eksctl_command(cluster_name, region, principal_arn)
        status["awsAuthSnippet"] = _aws_auth_snippet(cluster_name, principal_arn)
        return status

    eks = await asyncio.to_thread(_eks_client_for, conn, region)

    def _read() -> dict:
        try:
            associated = eks.list_associated_access_policies(
                clusterName=cluster_name, principalArn=principal_arn
            ).get("accessPolicies", [])
        except ClientError as exc:
            code = str(exc.response.get("Error", {}).get("Code", "") or "")
            if code == "ResourceNotFoundException":
                return {"entryExists": False, "arns": [], "readable": True}
            if code in _EKS_ACCESS_READ_DENIED_CODES:
                return {"entryExists": None, "arns": [], "readable": False}
            raise
        return {
            "entryExists": True,
            "arns": [str(entry.get("policyArn") or "") for entry in associated],
            "readable": True,
        }

    try:
        snapshot = await asyncio.to_thread(_read)
    except ClientError as exc:
        detail = exc.response.get("Error", {}).get("Message") or str(exc)
        raise HTTPException(502, f"AWS EKS rejected the access status read: {detail}") from None

    arns = [arn for arn in snapshot["arns"] if arn]
    status["entryExists"] = snapshot["entryExists"]
    status["associatedPolicyArns"] = arns
    for arn in arns:
        level = _EKS_POLICY_LEVEL_BY_ARN.get(arn)
        if level:
            # A Tesserak-managed tier names the grant; any third-party policy sharing the
            # entry is listed in `associatedPolicyArns` but does not define the tier.
            status["currentLevel"] = level
            break
    if not snapshot["readable"]:
        status["reason"] = (
            "The workspace connector cannot read its own EKS access policies, so the current "
            "tier is unknown. Granting a tier still replaces any Tesserak-managed grant."
        )
    return status
