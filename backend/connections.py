from collections import OrderedDict
from dataclasses import dataclass
from typing import Any, Dict, List, Literal, Optional, Tuple, Union
from fastapi import HTTPException
from pydantic import BaseModel
from datetime import datetime, timezone
import asyncio
import hashlib
import os
import re
import secrets
import threading
import boto3
from botocore import UNSIGNED
from botocore.config import Config
from sqlalchemy.exc import IntegrityError
import time
import uuid

from db import AwsConnectionRecord, DatabaseManager, SettingRecord, get_db, normalize_email
import aws_oidc

STS_BOTO_CONFIG = Config(connect_timeout=4, read_timeout=6, retries={"max_attempts": 1})
STS_UNSIGNED_BOTO_CONFIG = Config(
    signature_version=UNSIGNED,
    connect_timeout=4,
    read_timeout=6,
    retries={"max_attempts": 1},
)
AWS_CLIENT_CONFIG = Config(connect_timeout=5, read_timeout=15, retries={"max_attempts": 1})
STS_CACHE_TTL_SECONDS = 60.0
STS_CREDENTIAL_DURATION_SECONDS = 3600
STS_REFRESH_BUFFER_SECONDS = 300.0

VALID_AUTH_METHODS = ("access_key", "iam_role", "oidc_role", "host_role")
AuthMethod = Literal["access_key", "iam_role", "oidc_role", "host_role"]


def is_host_role_enabled() -> bool:
    return (os.getenv("TESSERAK_ENABLE_HOST_ROLE") or "").strip().lower() in ("1", "true", "yes", "on")
_ROLE_ARN_RE = re.compile(
    r"^arn:aws(?:-[a-z-]+)?:iam::(\d{12}):role/(?:[A-Za-z0-9+=,.@_-]+/)*[A-Za-z0-9+=,.@_-]+$"
)
_STS_OR_IAM_ARN_ACCT_RE = re.compile(r"^arn:aws(?:-[a-z-]+)?:(?:iam|sts)::(\d{12}):")
_ASSUMED_ROLE_ARN_RE = re.compile(r"^arn:(aws(?:-[a-z-]+)?):sts::(\d{12}):assumed-role/([^/]+)/.+$")
_SESSION_NAME_SANITIZE_RE = re.compile(r"[^A-Za-z0-9+=,.@-]+")
_ACCOUNT_ID_12_RE = re.compile(r"^\d{12}$")

_ORIG_BOTO3_CLIENT = boto3.client
_ORIG_BOTO3_SESSION = boto3.Session

_ACCOUNT_CONN_CACHE_TTL_SECONDS = 30.0
_ACCOUNT_CONN_CACHE_MAX_ENTRIES = 1024
_ACCOUNT_CONN_CACHE: "OrderedDict[tuple[int, str, str], tuple[float, Connection]]" = OrderedDict()

_POOL_LOCK = threading.Lock()
_POOL_EPOCH = 0
_LAST_BOTO3_CLIENT = boto3.client
_BOTO_POOL_LOCAL = threading.local()
_BOTO_POOL_MAX_PER_THREAD = 16

_SHARED_CREDS_LOCK = threading.RLock()
_SHARED_CREDS_EPOCH = 0
_SHARED_CREDS_CACHE: Dict[Tuple[str, ...], "ResolvedAwsCredentials"] = {}
_LAST_CREDS_BOTO3_CLIENT = boto3.client
_LAST_CREDS_BOTO3_SESSION = boto3.Session


def _secret_digest(secret_key: str) -> str:
    return hashlib.sha256((secret_key or "").encode("utf-8")).hexdigest()[:16]


def extract_account_id_from_role_arn(role_arn: Optional[str]) -> Optional[str]:
    if not role_arn:
        return None
    m = _ROLE_ARN_RE.match(role_arn.strip())
    return m.group(1) if m else None


def extract_account_id_from_sts_arn(arn: Optional[str]) -> Optional[str]:
    if not arn:
        return None
    m = _STS_OR_IAM_ARN_ACCT_RE.match(arn.strip())
    return m.group(1) if m else None


def build_synthetic_access_key(
    auth_method: str,
    *,
    account_id: Optional[str] = None,
    role_arn: Optional[str] = None,
    access_key: Optional[str] = None,
) -> str:
    method = (auth_method or "access_key").strip()
    if method == "access_key":
        return (access_key or "").strip()
    if method in ("iam_role", "oidc_role"):
        acct = extract_account_id_from_role_arn(role_arn) or (account_id or "").strip() or "unknown"
    else:
        acct = (account_id or "").strip() or extract_account_id_from_role_arn(role_arn) or "unknown"
    if method == "host_role":
        return f"host:{acct}"
    role_digest = hashlib.sha256((role_arn or "").strip().encode("utf-8")).hexdigest()[:16]
    if method == "iam_role":
        return f"role:{acct}:{role_digest}"
    if method == "oidc_role":
        return f"oidc:{acct}:{role_digest}"
    raise ValueError(f"Unsupported auth_method: {auth_method}")


def mask_access_key(access_key: Optional[str]) -> str:
    ak = (access_key or "").strip()
    if not ak:
        return ""
    if ak.startswith(("role:", "oidc:", "host:")):
        return ak
    if len(ak) <= 8:
        return "••••••••"
    return f"{ak[:4]}••••••••{ak[-4:]}"


def format_credential_hint(connection: Any, account_id: Optional[str] = None) -> str:
    auth_method = (getattr(connection, "authMethod", "access_key") or "access_key").strip()
    role_arn = (getattr(connection, "roleArn", None) or "").strip()
    ak = (getattr(connection, "accessKey", "") or "").strip()
    acct = (account_id or getattr(connection, "accountId", None) or "").strip()
    if auth_method in ("iam_role", "oidc_role"):
        return role_arn or mask_access_key(ak) or ("IAM Role" if auth_method == "iam_role" else "OIDC Role")
    if auth_method == "host_role":
        return f"host:{acct}" if acct else (mask_access_key(ak) or "Host Role")
    return mask_access_key(ak) or "Configured"


def normalize_principal_arn(arn: Optional[str]) -> Optional[str]:
    clean = (arn or "").strip()
    if not clean:
        return None
    m = _ASSUMED_ROLE_ARN_RE.match(clean)
    if m:
        partition, acct, role_name = m.groups()
        return f"arn:{partition}:iam::{acct}:role/{role_name}"
    return clean


def extract_tesserak_role_suffix(role_arn: Optional[str]) -> Optional[str]:
    clean = (role_arn or "").strip()
    if not clean or not _ROLE_ARN_RE.match(clean):
        return None
    role_name = clean.rsplit("/", 1)[-1]
    if role_name.startswith("TesserakRole-"):
        suffix = role_name[len("TesserakRole-") :]
        return suffix if suffix else None
    return None


def _get_assume_role_base_credentials() -> Tuple[Optional[str], Optional[str], Optional[str]]:
    ak = os.getenv("TESSERAK_ASSUME_ROLE_ACCESS_KEY_ID", "").strip()
    sk = os.getenv("TESSERAK_ASSUME_ROLE_SECRET_ACCESS_KEY", "").strip()
    tok = os.getenv("TESSERAK_ASSUME_ROLE_SESSION_TOKEN", "").strip()
    if bool(ak) != bool(sk):
        raise ValueError(
            "Both TESSERAK_ASSUME_ROLE_ACCESS_KEY_ID and TESSERAK_ASSUME_ROLE_SECRET_ACCESS_KEY must be set together."
        )
    if tok and not (ak and sk):
        raise ValueError(
            "TESSERAK_ASSUME_ROLE_SESSION_TOKEN requires TESSERAK_ASSUME_ROLE_ACCESS_KEY_ID and TESSERAK_ASSUME_ROLE_SECRET_ACCESS_KEY."
        )
    if ak and sk:
        return ak, sk, (tok or None)
    return None, None, None


def _get_assume_role_base_sts_client(region: str) -> Any:
    clean_region = (region or "us-east-1").strip() or "us-east-1"
    ak, sk, tok = _get_assume_role_base_credentials()
    if ak and sk:
        return get_boto_client(
            "sts",
            access_key=ak,
            secret_key=sk,
            session_token=tok,
            region=clean_region,
            config=STS_BOTO_CONFIG,
        )
    if boto3.Session is not _ORIG_BOTO3_SESSION and boto3.client is _ORIG_BOTO3_CLIENT:
        return boto3.Session(region_name=clean_region).client("sts", config=STS_BOTO_CONFIG)
    return get_boto_client(
        "sts",
        region=clean_region,
        config=STS_BOTO_CONFIG,
    )


def get_assume_role_caller_identity(region: Optional[str] = None) -> Dict[str, Optional[str]]:
    """Inspect the base AWS caller identity/ARN used for sts:AssumeRole without raising."""
    clean_region = (
        (region or os.getenv("TESSERAK_DEFAULT_AWS_REGION") or os.getenv("AWS_DEFAULT_REGION") or os.getenv("AWS_REGION") or "us-east-1")
        .strip()
        or "us-east-1"
    )
    try:
        sts_client = _get_assume_role_base_sts_client(clean_region)
        ident = sts_client.get_caller_identity()
        raw_arn = ident.get("Arn") if isinstance(ident, dict) else None
        if not isinstance(raw_arn, str) or not raw_arn.strip():
            return {
                "callerArn": None,
                "callerError": "STS GetCallerIdentity did not return a caller ARN.",
            }
        return {
            "callerArn": normalize_principal_arn(raw_arn),
            "callerError": None,
        }
    except Exception as exc:
        err = str(exc).strip() or "Unable to resolve Tesserak AWS caller identity."
        return {
            "callerArn": None,
            "callerError": err,
        }


def discover_eks_companion_roles_sync(
    resolved: "ResolvedAwsCredentials",
    role_arn: Optional[str],
    cluster_role_arn: Optional[str] = None,
    node_role_arn: Optional[str] = None,
) -> Tuple[Optional[str], Optional[str]]:
    """Auto-discover TesserakEKSClusterRole-<suffix> and TesserakEKSNodeGroupRole-<suffix> when omitted."""
    clean_cluster = (cluster_role_arn or "").strip() or None
    clean_node = (node_role_arn or "").strip() or None
    if clean_cluster and clean_node:
        return clean_cluster, clean_node
    suffix = extract_tesserak_role_suffix(role_arn)
    if not suffix:
        return clean_cluster, clean_node

    try:
        iam_client = get_boto_client(
            "iam",
            access_key=resolved.access_key,
            secret_key=resolved.secret_key,
            session_token=resolved.session_token,
            region=resolved.region,
            config=STS_BOTO_CONFIG,
        )
    except Exception:
        return clean_cluster, clean_node

    if not clean_cluster:
        try:
            resp = iam_client.get_role(RoleName=f"TesserakEKSClusterRole-{suffix}")
            arn = (resp.get("Role") or {}).get("Arn") if isinstance(resp, dict) else None
            if isinstance(arn, str) and _ROLE_ARN_RE.match(arn.strip()):
                clean_cluster = arn.strip()
        except Exception:
            pass

    if not clean_node:
        try:
            resp = iam_client.get_role(RoleName=f"TesserakEKSNodeGroupRole-{suffix}")
            arn = (resp.get("Role") or {}).get("Arn") if isinstance(resp, dict) else None
            if isinstance(arn, str) and _ROLE_ARN_RE.match(arn.strip()):
                clean_node = arn.strip()
        except Exception:
            pass

    return clean_cluster, clean_node


def _parse_expiration_ts(expiration: Any) -> Optional[float]:
    if expiration is None:
        return None
    if isinstance(expiration, datetime):
        dt = expiration if expiration.tzinfo is not None else expiration.replace(tzinfo=timezone.utc)
        return dt.timestamp()
    if isinstance(expiration, (int, float)):
        return float(expiration)
    if isinstance(expiration, str) and expiration.strip():
        try:
            dt = datetime.fromisoformat(expiration.strip().replace("Z", "+00:00"))
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            return dt.timestamp()
        except ValueError:
            return None
    return None


def _build_role_session_name(connection: Any) -> str:
    raw_label = getattr(connection, "accountName", None) or getattr(connection, "id", None) or "session"
    sanitized = _SESSION_NAME_SANITIZE_RE.sub("-", str(raw_label)).strip("-")
    candidate = f"tesserak-{sanitized}" if sanitized else "tesserak-session"
    candidate = candidate[:64].strip("-")
    return candidate if len(candidate) >= 2 else "tesserak-session"


def _read_oidc_web_identity_token(
    connection: Optional[Any] = None,
    *,
    org_id: Optional[str] = None,
    db: Optional[DatabaseManager] = None,
) -> str:
    for env_var in ("AWS_WEB_IDENTITY_TOKEN_FILE", "TESSERAK_OIDC_TOKEN_FILE"):
        token_path = os.getenv(env_var, "").strip()
        if token_path:
            if not os.path.isfile(token_path):
                raise RuntimeError(f"OIDC web identity token file not found at {token_path}")
            with open(token_path, "r", encoding="utf-8") as fh:
                token = fh.read().strip()
            if token:
                return token
            raise RuntimeError(f"OIDC web identity token file at {token_path} is empty")
    inline_token = os.getenv("TESSERAK_OIDC_TOKEN", "").strip()
    if inline_token:
        return inline_token

    clean_org = (
        org_id
        or getattr(connection, "orgId", None)
        or getattr(connection, "org_id", None)
        or ""
    ).strip()
    role_arn = (getattr(connection, "roleArn", None) or "").strip()
    target_acct = (
        extract_account_id_from_role_arn(role_arn)
        or (getattr(connection, "accountId", None) or "").strip()
    )
    if clean_org and _ACCOUNT_ID_12_RE.match(target_acct):
        return aws_oidc.mint_aws_web_identity_token(clean_org, target_acct, db=db)

    raise RuntimeError(
        "OIDC web identity token not found. Configure AWS_WEB_IDENTITY_TOKEN_FILE / "
        "TESSERAK_OIDC_TOKEN_FILE / TESSERAK_OIDC_TOKEN, or provide orgId and a 12-digit target AWS account ID."
    )


@dataclass(frozen=True)
class ResolvedAwsCredentials:
    access_key: str
    secret_key: str
    session_token: Optional[str] = None
    region: str = "us-east-1"
    account_id: Optional[str] = None
    auth_method: str = "access_key"
    expires_at: Optional[float] = None

    def is_expired(
        self,
        buffer_seconds: float = STS_REFRESH_BUFFER_SECONDS,
        now: Optional[float] = None,
    ) -> bool:
        if self.expires_at is None:
            return False
        current = time.time() if now is None else now
        return current >= (self.expires_at - buffer_seconds)


def _current_pool_epoch() -> int:
    with _POOL_LOCK:
        return _POOL_EPOCH


def _bump_pool_epoch() -> int:
    global _POOL_EPOCH
    with _POOL_LOCK:
        _POOL_EPOCH += 1
        return _POOL_EPOCH


def _clear_boto_pool_for_tests() -> None:
    global _LAST_BOTO3_CLIENT, _POOL_EPOCH, _SHARED_CREDS_EPOCH, _LAST_CREDS_BOTO3_CLIENT, _LAST_CREDS_BOTO3_SESSION
    with _POOL_LOCK:
        _LAST_BOTO3_CLIENT = boto3.client
        _POOL_EPOCH += 1
    with _SHARED_CREDS_LOCK:
        _LAST_CREDS_BOTO3_CLIENT = boto3.client
        _LAST_CREDS_BOTO3_SESSION = boto3.Session
        _SHARED_CREDS_EPOCH += 1
        _SHARED_CREDS_CACHE.clear()
    pool = getattr(_BOTO_POOL_LOCAL, "clients", None)
    if isinstance(pool, OrderedDict):
        pool.clear()


def _invalidate_account_conn_cache(
    engine_id: int,
    *,
    user_email: Optional[str] = None,
    org_id: Optional[str] = None,
    access_key: Optional[str] = None,
) -> None:
    norm_email = normalize_email(user_email) if user_email else None
    clean_org = org_id.strip() if org_id else None
    targets = {t for t in (norm_email, clean_org) if t is not None}
    with _POOL_LOCK:
        keys_to_drop = []
        for k, (_, conn) in _ACCOUNT_CONN_CACHE.items():
            if k[0] != engine_id:
                continue
            if targets and k[1] not in targets:
                continue
            if access_key is not None and conn.accessKey != access_key:
                continue
            keys_to_drop.append(k)
        for k in keys_to_drop:
            _ACCOUNT_CONN_CACHE.pop(k, None)


def get_boto_client(
    service: str,
    *,
    access_key: Optional[str] = None,
    secret_key: Optional[str] = None,
    session_token: Optional[str] = None,
    region: Optional[str] = None,
    config: Optional[Config] = None,
) -> Any:
    """Return a thread-local pooled boto3 client keyed by credentials digest (incl. session_token), region, service, and epoch."""
    global _LAST_BOTO3_CLIENT, _POOL_EPOCH
    clean_region = region or "us-east-1"
    with _POOL_LOCK:
        if boto3.client is not _LAST_BOTO3_CLIENT:
            _LAST_BOTO3_CLIENT = boto3.client
            _POOL_EPOCH += 1
        epoch = _POOL_EPOCH

    client_kwargs: Dict[str, Any] = {
        "region_name": clean_region,
        "config": config or AWS_CLIENT_CONFIG,
    }
    if access_key is None and secret_key is None:
        if session_token:
            raise ValueError("session_token requires explicit access_key and secret_key.")
        key_ak = "__default__"
    else:
        if not access_key or not secret_key:
            raise ValueError("Both access_key and secret_key are required when using explicit AWS credentials.")
        key_ak = access_key
        client_kwargs["aws_access_key_id"] = access_key
        client_kwargs["aws_secret_access_key"] = secret_key
        if session_token:
            client_kwargs["aws_session_token"] = session_token

    is_unsigned = config is not None and getattr(config, "signature_version", None) is UNSIGNED
    key = (
        key_ak,
        _secret_digest(secret_key or ""),
        _secret_digest(session_token or ""),
        clean_region,
        service,
        "unsigned" if is_unsigned else "signed",
        epoch,
    )
    pool = getattr(_BOTO_POOL_LOCAL, "clients", None)
    if not isinstance(pool, OrderedDict):
        pool = OrderedDict()
        _BOTO_POOL_LOCAL.clients = pool

    client = pool.get(key)
    if client is not None:
        pool.move_to_end(key)
        return client

    client = boto3.client(service, **client_kwargs)
    pool[key] = client
    pool.move_to_end(key)
    while len(pool) > _BOTO_POOL_MAX_PER_THREAD:
        _, evicted = pool.popitem(last=False)
        try:
            evicted.close()
        except Exception:
            pass
    return client


def _connection_creds_cache_key(
    connection: Any,
    region: str,
    *,
    org_id: Optional[str] = None,
) -> Tuple[str, ...]:
    conn_id = str(getattr(connection, "id", "") or "")
    auth_method = (getattr(connection, "authMethod", "access_key") or "access_key").strip()
    role_arn = (getattr(connection, "roleArn", None) or "").strip()
    ext_id = getattr(connection, "externalId", None) or ""
    ak = (getattr(connection, "accessKey", "") or "").strip()
    sk = getattr(connection, "secretKey", "") or ""
    acct = (getattr(connection, "accountId", None) or "").strip()
    if auth_method == "host_role" and not acct and ak.startswith("host:"):
        acct = ak.split(":", 1)[1].strip()
    synth_key = build_synthetic_access_key(
        auth_method,
        account_id=acct,
        role_arn=role_arn,
        access_key=ak,
    )
    base_caller_digest = ""
    if auth_method == "iam_role":
        base_ak = os.getenv("TESSERAK_ASSUME_ROLE_ACCESS_KEY_ID", "").strip()
        base_sk = os.getenv("TESSERAK_ASSUME_ROLE_SECRET_ACCESS_KEY", "").strip()
        base_tok = os.getenv("TESSERAK_ASSUME_ROLE_SESSION_TOKEN", "").strip()
        base_caller_digest = _secret_digest(f"{base_ak}:{base_sk}:{base_tok}")
    elif auth_method == "oidc_role":
        clean_org = (
            org_id
            or getattr(connection, "orgId", None)
            or getattr(connection, "org_id", None)
            or ""
        ).strip()
        aws_tok_file = os.getenv("AWS_WEB_IDENTITY_TOKEN_FILE", "").strip()
        tsrk_tok_file = os.getenv("TESSERAK_OIDC_TOKEN_FILE", "").strip()
        tsrk_tok_val = os.getenv("TESSERAK_OIDC_TOKEN", "").strip()
        issuer_url = aws_oidc.get_oidc_issuer_url()
        base_caller_digest = _secret_digest(
            f"{clean_org}:{issuer_url}:{aws_tok_file}:{tsrk_tok_file}:{tsrk_tok_val}"
        )
    return (
        conn_id,
        synth_key,
        auth_method,
        role_arn,
        _secret_digest(ext_id),
        _secret_digest(sk),
        base_caller_digest,
        region,
    )


def _resolve_credentials_with_cache(
    connection: Any,
    *,
    region: Optional[str] = None,
    force_refresh: bool = False,
    cache: Dict[Tuple[str, ...], ResolvedAwsCredentials],
    lock: threading.RLock,
    get_epoch: Any,
    db: Optional[DatabaseManager] = None,
    org_id: Optional[str] = None,
) -> ResolvedAwsCredentials:
    err = _validate_connection_fields(connection)
    if err:
        raise ValueError(err)

    auth_method = (getattr(connection, "authMethod", "access_key") or "access_key").strip()
    clean_region = (region or getattr(connection, "region", None) or "us-east-1").strip() or "us-east-1"
    acct_hint = (getattr(connection, "accountId", None) or "").strip() or None
    effective_org = (
        org_id
        or getattr(connection, "orgId", None)
        or getattr(connection, "org_id", None)
        or ""
    ).strip() or None

    if auth_method == "access_key":
        return ResolvedAwsCredentials(
            access_key=(getattr(connection, "accessKey", "") or "").strip(),
            secret_key=getattr(connection, "secretKey", "") or "",
            session_token=None,
            region=clean_region,
            account_id=acct_hint,
            auth_method="access_key",
            expires_at=None,
        )

    cache_key = _connection_creds_cache_key(connection, clean_region, org_id=effective_org)
    with lock:
        if not force_refresh:
            cached = cache.get(cache_key)
            if cached is not None and not cached.is_expired(buffer_seconds=STS_REFRESH_BUFFER_SECONDS):
                return cached
        start_epoch = get_epoch()

    if auth_method == "iam_role":
        role_arn = (getattr(connection, "roleArn", None) or "").strip()
        external_id = (getattr(connection, "externalId", None) or "").strip() or None
        sts_client = _get_assume_role_base_sts_client(clean_region)
        assume_kwargs: Dict[str, Any] = {
            "RoleArn": role_arn,
            "RoleSessionName": _build_role_session_name(connection),
            "DurationSeconds": STS_CREDENTIAL_DURATION_SECONDS,
        }
        if external_id:
            assume_kwargs["ExternalId"] = external_id
        resp = sts_client.assume_role(**assume_kwargs)
        creds = resp["Credentials"]
        expires_at = _parse_expiration_ts(creds.get("Expiration"))
        if expires_at is None:
            expires_at = time.time() + STS_CREDENTIAL_DURATION_SECONDS
        assumed_arn = (resp.get("AssumedRoleUser") or {}).get("Arn")
        resolved_acct = (
            extract_account_id_from_sts_arn(assumed_arn)
            or extract_account_id_from_role_arn(role_arn)
            or acct_hint
        )
        resolved = ResolvedAwsCredentials(
            access_key=creds["AccessKeyId"],
            secret_key=creds["SecretAccessKey"],
            session_token=creds["SessionToken"],
            region=clean_region,
            account_id=resolved_acct,
            auth_method="iam_role",
            expires_at=expires_at,
        )
        with lock:
            if get_epoch() == start_epoch:
                cache[cache_key] = resolved
        return resolved

    if auth_method == "oidc_role":
        role_arn = (getattr(connection, "roleArn", None) or "").strip()
        web_token = _read_oidc_web_identity_token(connection, org_id=effective_org, db=db)
        sts_client = get_boto_client(
            "sts",
            region=clean_region,
            config=STS_UNSIGNED_BOTO_CONFIG,
        )
        resp = sts_client.assume_role_with_web_identity(
            RoleArn=role_arn,
            RoleSessionName=_build_role_session_name(connection),
            WebIdentityToken=web_token,
            DurationSeconds=STS_CREDENTIAL_DURATION_SECONDS,
        )
        creds = resp["Credentials"]
        expires_at = _parse_expiration_ts(creds.get("Expiration"))
        if expires_at is None:
            expires_at = time.time() + STS_CREDENTIAL_DURATION_SECONDS
        assumed_arn = (resp.get("AssumedRoleUser") or {}).get("Arn")
        resolved_acct = (
            extract_account_id_from_sts_arn(assumed_arn)
            or extract_account_id_from_role_arn(role_arn)
            or acct_hint
        )
        resolved = ResolvedAwsCredentials(
            access_key=creds["AccessKeyId"],
            secret_key=creds["SecretAccessKey"],
            session_token=creds["SessionToken"],
            region=clean_region,
            account_id=resolved_acct,
            auth_method="oidc_role",
            expires_at=expires_at,
        )
        with lock:
            if get_epoch() == start_epoch:
                cache[cache_key] = resolved
        return resolved

    if auth_method == "host_role":
        session = boto3.Session(region_name=clean_region)
        raw_creds = session.get_credentials()
        if raw_creds is None:
            raise RuntimeError("No host AWS credentials available in the runtime environment.")
        frozen = raw_creds.get_frozen_credentials()
        if not frozen or not frozen.access_key or not frozen.secret_key:
            raise RuntimeError("No host AWS credentials available in the runtime environment.")
        expiry_raw = getattr(raw_creds, "_expiry_time", None)
        expires_at = _parse_expiration_ts(expiry_raw)
        resolved = ResolvedAwsCredentials(
            access_key=frozen.access_key,
            secret_key=frozen.secret_key,
            session_token=frozen.token,
            region=clean_region,
            account_id=acct_hint,
            auth_method="host_role",
            expires_at=expires_at,
        )
        if expires_at is not None:
            with lock:
                if get_epoch() == start_epoch:
                    cache[cache_key] = resolved
        return resolved

    raise ValueError(f"Unsupported auth_method: {auth_method}")


def resolve_connection_credentials_sync(
    connection: Any,
    *,
    region: Optional[str] = None,
    force_refresh: bool = False,
    connection_manager: Any = None,
    allow_raw_fallback: bool = False,
    org_id: Optional[str] = None,
) -> ResolvedAwsCredentials:
    """Resolve AWS credentials for a Connection or duck-typed test SimpleNamespace."""
    global _LAST_CREDS_BOTO3_CLIENT, _LAST_CREDS_BOTO3_SESSION, _SHARED_CREDS_EPOCH
    clean_region = (region or getattr(connection, "region", None) or "us-east-1").strip() or "us-east-1"

    def _fallback_if_allowed(exc: ValueError) -> ResolvedAwsCredentials:
        if (
            allow_raw_fallback
            and not isinstance(connection, Connection)
            and not hasattr(connection, "authMethod")
        ):
            return ResolvedAwsCredentials(
                access_key=getattr(connection, "accessKey", None),
                secret_key=getattr(connection, "secretKey", None),
                session_token=getattr(connection, "sessionToken", None),
                region=clean_region,
                account_id=getattr(connection, "accountId", None),
                auth_method="access_key",
                expires_at=None,
            )
        raise exc

    if connection_manager is not None and hasattr(connection_manager, "resolve_credentials_sync"):
        try:
            return connection_manager.resolve_credentials_sync(
                connection,
                region=clean_region,
                force_refresh=force_refresh,
                org_id=org_id,
            )
        except ValueError as exc:
            return _fallback_if_allowed(exc)

    with _SHARED_CREDS_LOCK:
        if boto3.client is not _LAST_CREDS_BOTO3_CLIENT or boto3.Session is not _LAST_CREDS_BOTO3_SESSION:
            _LAST_CREDS_BOTO3_CLIENT = boto3.client
            _LAST_CREDS_BOTO3_SESSION = boto3.Session
            _SHARED_CREDS_EPOCH += 1
            _SHARED_CREDS_CACHE.clear()

    try:
        return _resolve_credentials_with_cache(
            connection,
            region=clean_region,
            force_refresh=force_refresh,
            cache=_SHARED_CREDS_CACHE,
            lock=_SHARED_CREDS_LOCK,
            get_epoch=lambda: _SHARED_CREDS_EPOCH,
            db=get_db(),
            org_id=org_id,
        )
    except ValueError as exc:
        return _fallback_if_allowed(exc)


class ConnectionBase(BaseModel):
    authMethod: AuthMethod = "access_key"
    accessKey: str = ""
    secretKey: str = ""
    region: Optional[str] = None
    accountName: str
    type: str = "aws"
    roleArn: Optional[str] = None
    externalId: Optional[str] = None
    accountId: Optional[str] = None
    clusterRoleArn: Optional[str] = None
    nodeRoleArn: Optional[str] = None
    permissionTier: Optional[str] = None
    orgId: Optional[str] = None


class ConnectionPublic(BaseModel):
    id: str
    authMethod: AuthMethod = "access_key"
    accessKey: str = ""
    accessKeyMasked: str = ""
    hasSecretKey: bool = False
    hasExternalId: bool = False
    region: Optional[str] = None
    accountName: str
    type: str = "aws"
    roleArn: Optional[str] = None
    accountId: Optional[str] = None
    clusterRoleArn: Optional[str] = None
    nodeRoleArn: Optional[str] = None
    permissionTier: Optional[str] = None
    orgId: Optional[str] = None
    status: str
    createdAt: str
    createdBy: str
    lastUpdated: str


class ConnectionUpdate(BaseModel):
    authMethod: Optional[AuthMethod] = None
    accessKey: Optional[str] = None
    secretKey: Optional[str] = None
    region: Optional[str] = None
    accountName: Optional[str] = None
    roleArn: Optional[str] = None
    externalId: Optional[str] = None
    accountId: Optional[str] = None
    clusterRoleArn: Optional[str] = None
    nodeRoleArn: Optional[str] = None
    permissionTier: Optional[str] = None


class Connection(ConnectionBase):
    id: str
    status: str
    createdAt: str
    createdBy: str
    lastUpdated: str

    def to_public(self) -> ConnectionPublic:
        return to_public_connection(self)


def to_public_connection(connection: Connection) -> ConnectionPublic:
    masked = mask_access_key(connection.accessKey)
    return ConnectionPublic(
        id=connection.id,
        authMethod=connection.authMethod,
        accessKey=masked,
        accessKeyMasked=masked,
        hasSecretKey=bool(connection.secretKey),
        hasExternalId=bool(connection.externalId),
        region=connection.region,
        accountName=connection.accountName,
        type=connection.type,
        roleArn=connection.roleArn,
        accountId=connection.accountId,
        clusterRoleArn=connection.clusterRoleArn,
        nodeRoleArn=connection.nodeRoleArn,
        permissionTier=connection.permissionTier,
        orgId=connection.orgId,
        status=connection.status,
        createdAt=connection.createdAt,
        createdBy=connection.createdBy,
        lastUpdated=connection.lastUpdated,
    )


def _validate_connection_fields(connection: Any) -> Optional[str]:
    auth_method = (getattr(connection, "authMethod", "access_key") or "access_key").strip()
    if auth_method not in VALID_AUTH_METHODS:
        return f"Unsupported AWS authentication method: {auth_method}"
    if auth_method == "access_key":
        ak = (getattr(connection, "accessKey", "") or "").strip()
        sk = (getattr(connection, "secretKey", "") or "").strip()
        if not ak or not sk:
            return "AWS Access Key ID and Secret Access Key are required for access_key authentication"
    elif auth_method in ("iam_role", "oidc_role"):
        role_arn = (getattr(connection, "roleArn", None) or "").strip()
        if not role_arn or not _ROLE_ARN_RE.match(role_arn):
            return f"A valid IAM Role ARN is required for {auth_method} authentication"
    elif auth_method == "host_role":
        if not is_host_role_enabled():
            return (
                "Host / EC2 Instance Profile authentication is disabled. "
                "Set TESSERAK_ENABLE_HOST_ROLE=true to enable."
            )
    return None

class ConnectionManager:
    def __init__(self, storage_path: str = "connections", db: Optional[DatabaseManager] = None):
        self.storage_path = storage_path
        self.db = db or get_db()
        self._sts_cache: Dict[Tuple[Any, ...], Tuple[float, bool, str, Optional[str]]] = {}
        self._resolved_creds_cache: Dict[Tuple[str, ...], ResolvedAwsCredentials] = {}
        self._creds_epoch = 0
        self._creds_lock = threading.RLock()
        self._last_creds_boto3_client = boto3.client
        self._last_creds_boto3_session = boto3.Session
        self._create_lock = asyncio.Lock()
        self._onboarding_lock = threading.Lock()

    def _row_to_connection(self, row: AwsConnectionRecord, org_id: Optional[str] = None) -> Connection:
        effective_org_id = (org_id or getattr(row, "org_id", None) or "").strip() or None
        auth_method = getattr(row, "auth_method", None) or "access_key"
        external_id_enc = getattr(row, "external_id_enc", None)
        external_id = (
            self.db.decrypt_org_str(effective_org_id, external_id_enc)
            if external_id_enc
            else None
        ) or None
        return Connection(
            id=row.id,
            authMethod=auth_method,
            accessKey=row.access_key,
            secretKey=self.db.decrypt_org_str(effective_org_id, row.secret_key_enc),
            region=row.region,
            accountName=row.account_name,
            type=row.type,
            roleArn=getattr(row, "role_arn", None),
            externalId=external_id,
            accountId=getattr(row, "account_id", None),
            clusterRoleArn=getattr(row, "cluster_role_arn", None),
            nodeRoleArn=getattr(row, "node_role_arn", None),
            permissionTier=getattr(row, "permission_tier", None),
            orgId=effective_org_id,
            status=row.status,
            createdAt=row.created_at,
            createdBy=row.user_email,
            lastUpdated=row.last_updated,
        )

    def invalidate_cache(self, access_key: Optional[str] = None) -> None:
        global _SHARED_CREDS_EPOCH
        _bump_pool_epoch()
        _invalidate_account_conn_cache(id(self.db.engine), access_key=access_key)
        if not access_key:
            self._sts_cache.clear()
            with self._creds_lock:
                self._creds_epoch += 1
                self._resolved_creds_cache.clear()
            with _SHARED_CREDS_LOCK:
                _SHARED_CREDS_EPOCH += 1
                _SHARED_CREDS_CACHE.clear()
            return
        keys_to_drop = [k for k in self._sts_cache if k[0] == access_key]
        for k in keys_to_drop:
            self._sts_cache.pop(k, None)
        with self._creds_lock:
            self._creds_epoch += 1
            cred_keys_to_drop = [
                k for k in self._resolved_creds_cache
                if k[0] == access_key or k[1] == access_key
            ]
            for k in cred_keys_to_drop:
                self._resolved_creds_cache.pop(k, None)
        with _SHARED_CREDS_LOCK:
            _SHARED_CREDS_EPOCH += 1
            shared_drop = [
                k for k in _SHARED_CREDS_CACHE
                if k[0] == access_key or k[1] == access_key
            ]
            for k in shared_drop:
                _SHARED_CREDS_CACHE.pop(k, None)

    @staticmethod
    def _creds_cache_key(connection: Any, region: str, org_id: Optional[str] = None) -> Tuple[str, ...]:
        return _connection_creds_cache_key(connection, region, org_id=org_id)

    def resolve_credentials_sync(
        self,
        connection: Any,
        *,
        region: Optional[str] = None,
        force_refresh: bool = False,
        org_id: Optional[str] = None,
    ) -> ResolvedAwsCredentials:
        with self._creds_lock:
            if (
                boto3.client is not self._last_creds_boto3_client
                or boto3.Session is not self._last_creds_boto3_session
            ):
                self._last_creds_boto3_client = boto3.client
                self._last_creds_boto3_session = boto3.Session
                self._creds_epoch += 1
                self._resolved_creds_cache.clear()
        return _resolve_credentials_with_cache(
            connection,
            region=region,
            force_refresh=force_refresh,
            cache=self._resolved_creds_cache,
            lock=self._creds_lock,
            get_epoch=lambda: self._creds_epoch,
            db=self.db,
            org_id=org_id,
        )

    async def resolve_credentials(
        self,
        connection: Any,
        *,
        region: Optional[str] = None,
        force_refresh: bool = False,
        org_id: Optional[str] = None,
    ) -> ResolvedAwsCredentials:
        return await asyncio.to_thread(
            self.resolve_credentials_sync,
            connection,
            region=region,
            force_refresh=force_refresh,
            org_id=org_id,
        )

    @staticmethod
    def _test_sts_sync(
        access_key: Optional[str],
        secret_key: Optional[str],
        region: Optional[str],
        session_token: Optional[str] = None,
    ) -> str:
        client = get_boto_client(
            'sts',
            access_key=access_key,
            secret_key=secret_key,
            session_token=session_token,
            region=region or 'us-east-1',
            config=STS_BOTO_CONFIG,
        )
        identity = client.get_caller_identity()
        return identity['Account']

    def _test_connection_sync(
        self,
        connection: ConnectionBase,
        use_cache: bool = False,
        org_id: Optional[str] = None,
    ) -> str:
        auth_method = (getattr(connection, "authMethod", "access_key") or "access_key").strip()
        clean_region = (getattr(connection, "region", None) or "us-east-1").strip() or "us-east-1"
        if auth_method == "access_key":
            return self._test_sts_sync(connection.accessKey, connection.secretKey, clean_region)
        if auth_method == "host_role":
            return self._test_sts_sync(None, None, clean_region)
        resolved = self.resolve_credentials_sync(
            connection,
            region=clean_region,
            force_refresh=not use_cache,
            org_id=org_id,
        )
        return self._test_sts_sync(
            resolved.access_key,
            resolved.secret_key,
            resolved.region,
            session_token=resolved.session_token,
        )

    async def test_connection(
        self,
        connection: ConnectionBase,
        use_cache: bool = False,
        org_id: Optional[str] = None,
    ) -> tuple[bool, str, Optional[str]]:
        validation_err = _validate_connection_fields(connection)
        if validation_err:
            return (False, validation_err, None)

        auth_method = (getattr(connection, "authMethod", "access_key") or "access_key").strip()
        role_arn = (getattr(connection, "roleArn", None) or "").strip()
        ext_id = getattr(connection, "externalId", None) or ""
        effective_org = (
            org_id
            or getattr(connection, "orgId", None)
            or getattr(connection, "org_id", None)
            or ""
        ).strip() or None
        id_key = build_synthetic_access_key(
            auth_method,
            account_id=getattr(connection, "accountId", None),
            role_arn=role_arn,
            access_key=getattr(connection, "accessKey", ""),
        )
        base_caller_digest = ""
        if auth_method == "iam_role":
            base_ak = os.getenv("TESSERAK_ASSUME_ROLE_ACCESS_KEY_ID", "").strip()
            base_sk = os.getenv("TESSERAK_ASSUME_ROLE_SECRET_ACCESS_KEY", "").strip()
            base_tok = os.getenv("TESSERAK_ASSUME_ROLE_SESSION_TOKEN", "").strip()
            base_caller_digest = _secret_digest(f"{base_ak}:{base_sk}:{base_tok}")
        elif auth_method == "oidc_role":
            aws_tok_file = os.getenv("AWS_WEB_IDENTITY_TOKEN_FILE", "").strip()
            tsrk_tok_file = os.getenv("TESSERAK_OIDC_TOKEN_FILE", "").strip()
            tsrk_tok_val = os.getenv("TESSERAK_OIDC_TOKEN", "").strip()
            issuer_url = aws_oidc.get_oidc_issuer_url()
            base_caller_digest = _secret_digest(
                f"{effective_org or ''}:{issuer_url}:{aws_tok_file}:{tsrk_tok_file}:{tsrk_tok_val}"
            )
        cache_key = (
            id_key,
            _secret_digest(getattr(connection, "secretKey", "") or ""),
            _secret_digest(ext_id),
            (getattr(connection, "region", None) or "us-east-1"),
            auth_method,
            role_arn,
            base_caller_digest,
        )
        now_mono = time.monotonic()
        if use_cache:
            cached = self._sts_cache.get(cache_key)
            if cached and cached[0] > now_mono:
                return cached[1], cached[2], cached[3]

        try:
            account_id = await asyncio.to_thread(
                self._test_connection_sync,
                connection,
                use_cache,
                effective_org,
            )
            result = (True, "Connection successful", account_id)
            if id_key != "host:unknown" or use_cache:
                self._sts_cache[cache_key] = (time.monotonic() + STS_CACHE_TTL_SECONDS, *result)
            return result
        except Exception as e:
            error_message = str(e)
            if "InvalidClientTokenId" in error_message:
                result = (False, "Invalid AWS Access Key ID", None)
                if use_cache:
                    self._sts_cache[cache_key] = (time.monotonic() + 10.0, *result)
            elif "SignatureDoesNotMatch" in error_message:
                result = (False, "Invalid AWS Secret Access Key", None)
                if use_cache:
                    self._sts_cache[cache_key] = (time.monotonic() + 10.0, *result)
            elif "InvalidAccessKeyId" in error_message:
                result = (False, "Invalid AWS Access Key ID", None)
                if use_cache:
                    self._sts_cache[cache_key] = (time.monotonic() + 10.0, *result)
            elif "NoCredentialsError" in error_message or "Unable to locate credentials" in error_message:
                result = (False, "No host AWS credentials available in the runtime environment", None)
            else:
                print(f"Connection test failed: {error_message}")
                result = (False, f"Connection failed: {error_message}", None)
            return result

    def _encrypt_secret_for_scope(self, clean_org: Optional[str], value: Optional[str]) -> str:
        if not value:
            return ""
        return self.db.encrypt_org_str(clean_org, value) if clean_org else self.db.encrypt_str(value)

    def _encrypt_json_for_scope(self, clean_org: Optional[str], payload: Dict[str, Any]) -> str:
        if not payload:
            return ""
        if clean_org:
            try:
                return self.db.encrypt_org_json(clean_org, payload)
            except ValueError:
                pass
        return self.db.encrypt_json(payload)

    @staticmethod
    def get_assume_role_caller_identity(region: Optional[str] = None) -> Dict[str, Optional[str]]:
        return get_assume_role_caller_identity(region=region)

    def get_org_onboarding_metadata_sync(self, org_id: str) -> Dict[str, str]:
        clean_org = (org_id or "").strip()
        if not clean_org:
            raise ValueError("org_id is required")
        setting_key = f"aws_onboarding:{clean_org}"

        with self._onboarding_lock:
            with self.db.session_scope() as session:
                row = session.get(SettingRecord, setting_key)
                if row and row.value:
                    data = self.db.decrypt_org_json(clean_org, row.value)
                    tid = (data.get("tesserakIdentifier") or "").strip()
                    ext_id = (data.get("externalId") or "").strip()
                    if tid and ext_id:
                        return {
                            "tesserakIdentifier": tid,
                            "externalId": ext_id,
                        }

            payload = {
                "tesserakIdentifier": secrets.token_hex(6),
                "externalId": f"tsrk-{secrets.token_hex(16)}",
            }
            enc_val = self._encrypt_json_for_scope(clean_org, payload)
            try:
                with self.db.session_scope() as session:
                    existing = session.get(SettingRecord, setting_key)
                    if existing and existing.value:
                        data = self.db.decrypt_org_json(clean_org, existing.value)
                        tid = (data.get("tesserakIdentifier") or "").strip()
                        ext_id = (data.get("externalId") or "").strip()
                        if tid and ext_id:
                            return {
                                "tesserakIdentifier": tid,
                                "externalId": ext_id,
                            }
                        existing.value = enc_val
                    else:
                        session.add(SettingRecord(key=setting_key, value=enc_val))
                    return dict(payload)
            except IntegrityError:
                with self.db.session_scope() as session:
                    row = session.get(SettingRecord, setting_key)
                    if row and row.value:
                        data = self.db.decrypt_org_json(clean_org, row.value)
                        tid = (data.get("tesserakIdentifier") or "").strip()
                        ext_id = (data.get("externalId") or "").strip()
                        if tid and ext_id:
                            return {
                                "tesserakIdentifier": tid,
                                "externalId": ext_id,
                            }
                raise

    async def get_org_onboarding_metadata(self, org_id: str) -> Dict[str, str]:
        return await asyncio.to_thread(self.get_org_onboarding_metadata_sync, org_id)

    async def _discover_companion_roles_for_connection(
        self,
        connection: Any,
        *,
        cluster_role_arn: Optional[str] = None,
        node_role_arn: Optional[str] = None,
        org_id: Optional[str] = None,
    ) -> Tuple[Optional[str], Optional[str]]:
        clean_cluster = (cluster_role_arn if cluster_role_arn is not None else getattr(connection, "clusterRoleArn", None) or "").strip() or None
        clean_node = (node_role_arn if node_role_arn is not None else getattr(connection, "nodeRoleArn", None) or "").strip() or None
        auth_method = (getattr(connection, "authMethod", "access_key") or "access_key").strip()
        role_arn = (getattr(connection, "roleArn", None) or "").strip() or None
        if auth_method not in ("iam_role", "oidc_role") or not extract_tesserak_role_suffix(role_arn):
            return clean_cluster, clean_node
        if clean_cluster and clean_node:
            return clean_cluster, clean_node
        clean_region = (getattr(connection, "region", None) or "us-east-1").strip() or "us-east-1"
        try:
            resolved = await self.resolve_credentials(
                connection,
                region=clean_region,
                force_refresh=False,
                org_id=org_id,
            )
            return await asyncio.to_thread(
                discover_eks_companion_roles_sync,
                resolved,
                role_arn,
                clean_cluster,
                clean_node,
            )
        except Exception:
            return clean_cluster, clean_node

    async def test_connection_with_details(
        self,
        connection: ConnectionBase,
        use_cache: bool = False,
        org_id: Optional[str] = None,
    ) -> Dict[str, Any]:
        is_valid, message, account_id = await self.test_connection(
            connection,
            use_cache=use_cache,
            org_id=org_id,
        )
        auth_method = (getattr(connection, "authMethod", "access_key") or "access_key").strip()
        role_arn = (getattr(connection, "roleArn", None) or "").strip() or None
        permission_tier = (getattr(connection, "permissionTier", None) or "").strip() or None
        cluster_role = (getattr(connection, "clusterRoleArn", None) or "").strip() or None
        node_role = (getattr(connection, "nodeRoleArn", None) or "").strip() or None

        if is_valid:
            cluster_role, node_role = await self._discover_companion_roles_for_connection(
                connection,
                cluster_role_arn=cluster_role,
                node_role_arn=node_role,
                org_id=org_id,
            )

        return {
            "valid": is_valid,
            "message": message,
            "accountId": account_id if is_valid else None,
            "authMethod": auth_method,
            "roleArn": role_arn,
            "permissionTier": permission_tier,
            "clusterRoleArn": cluster_role,
            "nodeRoleArn": node_role,
            "credentialHint": format_credential_hint(
                connection,
                account_id=account_id if is_valid else getattr(connection, "accountId", None),
            ),
        }

    def _find_account_conflict_sync(
        self,
        account_id: Optional[str],
        org_id: Optional[str] = None,
        user_email: Optional[str] = None,
        *,
        connection_type: str = "aws",
        exclude_connection_id: Optional[str] = None,
        self_access_key: Optional[str] = None,
    ) -> Optional[Dict[str, Optional[str]]]:
        """Locate a connector already bound to `account_id` anywhere in Tesserak.

        `TesserakRole-*` grants account-wide EKS permissions, so letting a second workspace
        connect the same AWS account would expose the first workspace's clusters (and their
        access entries) to cross-tenant read/write. Uniqueness is enforced here in the
        application layer rather than with a DB unique index so duplicate rows written
        before this check still let Tesserak start and serve reads.

        Returns None when the account is free, otherwise the conflicting connector's scope
        (`same_workspace` | `other_workspace`), id and owning workspace.
        """
        clean_acct = (account_id or "").strip()
        if not clean_acct:
            return None
        clean_type = (connection_type or "aws").strip() or "aws"
        clean_org = (org_id or "").strip() or None
        clean_email = normalize_email(user_email) if user_email else None
        clean_key = (self_access_key or "").strip() or None
        clean_exclude = (exclude_connection_id or "").strip() or None

        with self.db.session_scope() as session:
            rows = (
                session.query(
                    AwsConnectionRecord.id,
                    AwsConnectionRecord.org_id,
                    AwsConnectionRecord.user_email,
                    AwsConnectionRecord.access_key,
                )
                .filter(AwsConnectionRecord.account_id == clean_acct)
                .filter(AwsConnectionRecord.type == clean_type)
                .all()
            )

        for row_id, row_org, row_email, row_key in rows:
            row_id = row_id or ""
            if clean_exclude and row_id == clean_exclude:
                continue
            row_org = (row_org or "").strip() or None
            same_scope = row_org == clean_org if clean_org else (row_email or "") == (clean_email or "")
            # Re-saving the identical credential identity in the same scope is an in-place
            # update of that connector, not a second connector for the account.
            if clean_key and same_scope and (row_key or "") == (clean_key or ""):
                continue
            return {
                "scope": "same_workspace" if same_scope else "other_workspace",
                "connectionId": row_id,
                "orgId": row_org,
            }
        return None

    async def find_account_conflict(
        self,
        account_id: Optional[str],
        org_id: Optional[str] = None,
        user_email: Optional[str] = None,
        *,
        connection_type: str = "aws",
        exclude_connection_id: Optional[str] = None,
        self_access_key: Optional[str] = None,
    ) -> Optional[Dict[str, Optional[str]]]:
        """Async wrapper around :meth:`_find_account_conflict_sync` for request handlers."""
        return await asyncio.to_thread(
            self._find_account_conflict_sync,
            account_id,
            org_id,
            user_email,
            connection_type=connection_type,
            exclude_connection_id=exclude_connection_id,
            self_access_key=self_access_key,
        )

    @staticmethod
    def account_conflict_message(conflict: Dict[str, Optional[str]]) -> str:
        """Non-leaking conflict notice: never names the workspace or member that holds it."""
        account_id = (conflict.get("accountId") or "").strip()
        if conflict.get("scope") == "same_workspace":
            return (
                f"AWS account {account_id} is already connected in this workspace. "
                "Edit or remove the existing connector first."
            )
        return (
            f"AWS account {account_id} is already connected to another Tesserak workspace. "
            "Disconnect it there first before connecting it here."
        )

    async def _raise_account_conflict(
        self,
        account_id: Optional[str],
        org_id: Optional[str] = None,
        user_email: Optional[str] = None,
        *,
        connection_type: str = "aws",
        exclude_connection_id: Optional[str] = None,
        self_access_key: Optional[str] = None,
    ) -> None:
        conflict = await self.find_account_conflict(
            account_id,
            org_id,
            user_email,
            connection_type=connection_type,
            exclude_connection_id=exclude_connection_id,
            self_access_key=self_access_key,
        )
        if not conflict:
            return
        conflict["accountId"] = (account_id or "").strip()
        raise HTTPException(status_code=409, detail=self.account_conflict_message(conflict))

    def _upsert_connection_sync(
        self,
        connection: ConnectionBase,
        user_email: str,
        now: str,
        org_id: Optional[str] = None,
        account_id: Optional[str] = None,
    ) -> Connection:
        normalized_email = normalize_email(user_email)
        auth_method = (getattr(connection, "authMethod", "access_key") or "access_key").strip()
        role_arn = (getattr(connection, "roleArn", None) or "").strip() or None
        ext_id = getattr(connection, "externalId", None)
        ext_id_clean = ext_id.strip() if isinstance(ext_id, str) and ext_id.strip() else None
        resolved_acct = (
            (account_id or "").strip()
            or (getattr(connection, "accountId", None) or "").strip()
            or extract_account_id_from_role_arn(role_arn)
            or None
        )
        normalized_key = build_synthetic_access_key(
            auth_method,
            account_id=resolved_acct,
            role_arn=role_arn,
            access_key=getattr(connection, "accessKey", ""),
        )
        cluster_role_arn = (getattr(connection, "clusterRoleArn", None) or "").strip() or None
        node_role_arn = (getattr(connection, "nodeRoleArn", None) or "").strip() or None
        permission_tier = (getattr(connection, "permissionTier", None) or "").strip() or None

        clean_org = org_id.strip() if org_id else None
        secret_enc = (
            self._encrypt_secret_for_scope(clean_org, connection.secretKey)
            if auth_method == "access_key"
            else ""
        )
        external_id_enc = (
            self._encrypt_secret_for_scope(clean_org, ext_id_clean)
            if ext_id_clean
            else None
        )

        with self.db.session_scope() as session:
            query = session.query(AwsConnectionRecord)
            if clean_org is not None:
                existing = (
                    query.filter(
                        AwsConnectionRecord.org_id == clean_org,
                        AwsConnectionRecord.type == connection.type,
                        AwsConnectionRecord.access_key == normalized_key,
                    ).first()
                )
            else:
                existing = (
                    query.filter(
                        AwsConnectionRecord.user_email == normalized_email,
                        AwsConnectionRecord.type == connection.type,
                        AwsConnectionRecord.access_key == normalized_key,
                    ).first()
                )
            if existing:
                existing.account_name = connection.accountName
                existing.secret_key_enc = secret_enc
                existing.region = connection.region
                existing.status = "connected"
                existing.last_updated = now
                existing.auth_method = auth_method
                existing.role_arn = role_arn
                existing.external_id_enc = external_id_enc
                existing.account_id = resolved_acct
                existing.cluster_role_arn = cluster_role_arn
                existing.node_role_arn = node_role_arn
                existing.permission_tier = permission_tier
                if clean_org is not None and not existing.org_id:
                    existing.org_id = clean_org
                row = existing
            else:
                connection_id = f"{connection.type}_{datetime.now(timezone.utc).strftime('%Y%m%d%H%M%S')}_{uuid.uuid4().hex[:6]}"
                row = AwsConnectionRecord(
                    id=connection_id,
                    org_id=clean_org,
                    user_email=normalized_email,
                    account_name=connection.accountName,
                    access_key=normalized_key,
                    secret_key_enc=secret_enc,
                    region=connection.region,
                    type=connection.type,
                    status="connected",
                    created_at=now,
                    last_updated=now,
                    auth_method=auth_method,
                    role_arn=role_arn,
                    external_id_enc=external_id_enc,
                    account_id=resolved_acct,
                    cluster_role_arn=cluster_role_arn,
                    node_role_arn=node_role_arn,
                    permission_tier=permission_tier,
                )
                session.add(row)
            session.flush()
            result = self._row_to_connection(row, org_id=clean_org)
        self.invalidate_cache(normalized_key)
        if auth_method == "host_role":
            self.invalidate_cache("host:unknown")
        _invalidate_account_conn_cache(id(self.db.engine), user_email=normalized_email, org_id=clean_org)
        return result

    def _update_connection_sync(
        self,
        connection_id: str,
        merged: Connection,
        now: str,
        org_id: Optional[str] = None,
        account_id: Optional[str] = None,
    ) -> Optional[Connection]:
        clean_org = org_id.strip() if org_id else None
        old_key: Optional[str] = None
        new_key: Optional[str] = None
        row_email: Optional[str] = None
        row_org_id: Optional[str] = None
        with self.db.session_scope() as session:
            if clean_org is not None:
                row = (
                    session.query(AwsConnectionRecord)
                    .filter(
                        AwsConnectionRecord.id == connection_id,
                        AwsConnectionRecord.org_id == clean_org,
                    )
                    .first()
                )
            else:
                row = session.get(AwsConnectionRecord, connection_id)
            if not row:
                return None

            old_key = row.access_key
            row_email = row.user_email
            row_org_id = row.org_id
            effective_org = clean_org or row.org_id

            auth_method = (merged.authMethod or "access_key").strip()
            role_arn = (merged.roleArn or "").strip() or None
            ext_id_clean = merged.externalId.strip() if isinstance(merged.externalId, str) and merged.externalId.strip() else None
            if auth_method in ("iam_role", "oidc_role"):
                resolved_acct = (
                    (account_id or "").strip()
                    or extract_account_id_from_role_arn(role_arn)
                    or (merged.accountId or "").strip()
                    or None
                )
            else:
                resolved_acct = (
                    (account_id or "").strip()
                    or (merged.accountId or "").strip()
                    or extract_account_id_from_role_arn(role_arn)
                    or None
                )
            new_key = build_synthetic_access_key(
                auth_method,
                account_id=resolved_acct,
                role_arn=role_arn,
                access_key=merged.accessKey,
            )

            row.account_name = merged.accountName
            row.access_key = new_key
            row.secret_key_enc = (
                self._encrypt_secret_for_scope(effective_org, merged.secretKey)
                if auth_method == "access_key"
                else ""
            )
            row.region = merged.region
            row.last_updated = now
            row.auth_method = auth_method
            row.role_arn = role_arn
            row.external_id_enc = (
                self._encrypt_secret_for_scope(effective_org, ext_id_clean)
                if ext_id_clean
                else None
            )
            row.account_id = resolved_acct
            row.cluster_role_arn = (merged.clusterRoleArn or "").strip() or None
            row.node_role_arn = (merged.nodeRoleArn or "").strip() or None
            row.permission_tier = (merged.permissionTier or "").strip() or None
            if account_id:
                row.status = "connected"

            try:
                session.flush()
            except IntegrityError as exc:
                raise ValueError("An AWS connection with these credentials already exists in this workspace.") from exc
            result = self._row_to_connection(row, org_id=effective_org)

        if old_key:
            self.invalidate_cache(old_key)
        if new_key and new_key != old_key:
            self.invalidate_cache(new_key)
        if auth_method == "host_role":
            self.invalidate_cache("host:unknown")
        self.invalidate_cache(connection_id)
        _invalidate_account_conn_cache(id(self.db.engine), user_email=row_email, org_id=row_org_id)
        return result

    def _list_connections_sync(
        self,
        user_email: Optional[str] = None,
        org_id: Optional[str] = None,
    ) -> List[Connection]:
        clean_org = org_id.strip() if org_id else None
        with self.db.session_scope() as session:
            query = session.query(AwsConnectionRecord)
            if clean_org is not None:
                query = query.filter(AwsConnectionRecord.org_id == clean_org)
            elif user_email is not None:
                query = query.filter(AwsConnectionRecord.user_email == normalize_email(user_email))
            rows = query.order_by(AwsConnectionRecord.created_at.desc()).all()
            return [self._row_to_connection(r, org_id=clean_org) for r in rows]

    def _delete_connection_sync(self, connection_id: str, org_id: Optional[str] = None) -> bool:
        row_key: Optional[str] = None
        row_email: Optional[str] = None
        row_org_id: Optional[str] = None
        clean_org = org_id.strip() if org_id else None
        with self.db.session_scope() as session:
            if clean_org is not None:
                row = (
                    session.query(AwsConnectionRecord)
                    .filter(
                        AwsConnectionRecord.id == connection_id,
                        AwsConnectionRecord.org_id == clean_org,
                    )
                    .first()
                )
            else:
                row = session.get(AwsConnectionRecord, connection_id)
            if not row:
                return False
            row_key = row.access_key
            row_email = row.user_email
            row_org_id = row.org_id
            session.delete(row)
        self.invalidate_cache(row_key)
        self.invalidate_cache(connection_id)
        _invalidate_account_conn_cache(id(self.db.engine), user_email=row_email, org_id=row_org_id)
        return True

    def _get_connection_sync(
        self,
        connection_id: str,
        org_id: Optional[str] = None,
    ) -> Optional[Connection]:
        clean_org = org_id.strip() if org_id else None
        with self.db.session_scope() as session:
            if clean_org is not None:
                row = (
                    session.query(AwsConnectionRecord)
                    .filter(
                        AwsConnectionRecord.id == connection_id,
                        AwsConnectionRecord.org_id == clean_org,
                    )
                    .first()
                )
            else:
                row = session.get(AwsConnectionRecord, connection_id)
            return self._row_to_connection(row, org_id=clean_org) if row else None

    async def create_connection(
        self,
        connection: ConnectionBase,
        user_email: str,
        org_id: Optional[str] = None,
    ) -> Connection:
        effective_org = (org_id or getattr(connection, "orgId", None) or "").strip() or None
        # Test the connection first without blocking the event loop
        details = await self.test_connection_with_details(
            connection,
            use_cache=False,
            org_id=effective_org,
        )
        if not details["valid"]:
            raise ValueError(details["message"])
        verified_account_id = details["accountId"]
        effective_conn = connection
        if (
            details["clusterRoleArn"] != getattr(connection, "clusterRoleArn", None)
            or details["nodeRoleArn"] != getattr(connection, "nodeRoleArn", None)
        ):
            effective_conn = connection.model_copy(
                update={
                    "clusterRoleArn": details["clusterRoleArn"],
                    "nodeRoleArn": details["nodeRoleArn"],
                }
            )

        # One connector per AWS account globally: the account-wide TesserakRole grants would
        # otherwise let this connector reach clusters connected from any other workspace.
        # Resolve the account and synthetic key outside the lock (pure computation); the
        # conflict check itself runs *inside* the lock so two concurrent creates for one
        # account cannot both pass before either commits.
        resolved_account = (verified_account_id or "").strip() or (
            getattr(connection, "accountId", None) or ""
        ).strip() or (
            extract_account_id_from_role_arn((getattr(connection, "roleArn", None) or "").strip() or None)
            or ""
        ).strip()
        resolved_self_access_key = build_synthetic_access_key(
            (getattr(connection, "authMethod", "access_key") or "access_key").strip(),
            account_id=resolved_account or None,
            role_arn=(getattr(connection, "roleArn", None) or "").strip() or None,
            access_key=getattr(connection, "accessKey", ""),
        )

        now = datetime.now(timezone.utc).replace(tzinfo=None).isoformat()
        async with self._create_lock:
            await self._raise_account_conflict(
                resolved_account or None,
                effective_org,
                user_email,
                connection_type=getattr(connection, "type", "aws") or "aws",
                self_access_key=resolved_self_access_key,
            )
            return await asyncio.to_thread(
                self._upsert_connection_sync,
                effective_conn,
                user_email,
                now,
                effective_org,
                verified_account_id,
            )

    async def update_connection(
        self,
        connection_id: str,
        updates: Union[ConnectionUpdate, Dict[str, Any]],
        org_id: Optional[str] = None,
        *,
        validate: Optional[bool] = None,
    ) -> Optional[Connection]:
        existing = await self.get_connection(connection_id, org_id=org_id)
        if not existing:
            return None

        if isinstance(updates, BaseModel):
            patch_data = updates.model_dump(exclude_unset=True)
            for protected_key in ("id", "createdAt", "createdBy", "type", "orgId"):
                patch_data.pop(protected_key, None)
        elif isinstance(updates, dict):
            raw_dict = dict(updates)
            for protected_key in ("id", "createdAt", "createdBy", "type", "orgId"):
                raw_dict.pop(protected_key, None)
            patch_data = ConnectionUpdate.model_validate(raw_dict).model_dump(exclude_unset=True)
        else:
            raise TypeError("updates must be a ConnectionUpdate or dict")

        new_auth = patch_data.get("authMethod")
        effective_auth = new_auth or existing.authMethod
        if new_auth and new_auth != existing.authMethod:
            if new_auth in ("access_key", "host_role"):
                patch_data.setdefault("roleArn", None)
                patch_data.setdefault("externalId", None)
            elif new_auth == "oidc_role":
                patch_data.setdefault("externalId", None)
            if new_auth != "access_key":
                patch_data.setdefault("secretKey", "")
            if existing.authMethod != "access_key" and new_auth == "access_key":
                patch_data.setdefault("accessKey", "")

        credential_identity_changed = (
            ("authMethod" in patch_data and patch_data["authMethod"] != existing.authMethod)
            or (
                "accessKey" in patch_data
                and effective_auth == "access_key"
                and (patch_data["accessKey"] or "").strip() != existing.accessKey
            )
            or (
                "roleArn" in patch_data
                and effective_auth in ("iam_role", "oidc_role")
                and (patch_data["roleArn"] or "").strip() != (existing.roleArn or "").strip()
            )
        )
        if credential_identity_changed:
            if "clusterRoleArn" not in patch_data:
                patch_data["clusterRoleArn"] = None
            if "nodeRoleArn" not in patch_data:
                patch_data["nodeRoleArn"] = None
            if "accountId" not in patch_data:
                if effective_auth in ("iam_role", "oidc_role"):
                    candidate_role_arn = patch_data.get("roleArn", existing.roleArn)
                    patch_data["accountId"] = extract_account_id_from_role_arn(candidate_role_arn)
                else:
                    patch_data["accountId"] = None

        merged = existing.model_copy(update=patch_data)
        structural_err = _validate_connection_fields(merged)
        if structural_err:
            raise ValueError(structural_err)

        credential_fields = {"authMethod", "accessKey", "secretKey", "roleArn", "externalId"}
        credential_changed = any(k in patch_data for k in credential_fields)
        should_validate = validate if validate is not None else credential_changed

        verified_account_id: Optional[str] = None
        effective_org = (org_id or existing.orgId or "").strip() or None
        if should_validate:
            is_valid, message, verified_account_id = await self.test_connection(
                merged,
                use_cache=False,
                org_id=effective_org,
            )
            if not is_valid:
                raise ValueError(message)
            d_cluster, d_node = await self._discover_companion_roles_for_connection(
                merged,
                cluster_role_arn=merged.clusterRoleArn,
                node_role_arn=merged.nodeRoleArn,
                org_id=effective_org,
            )
            if d_cluster != merged.clusterRoleArn or d_node != merged.nodeRoleArn:
                merged = merged.model_copy(
                    update={
                        "clusterRoleArn": d_cluster,
                        "nodeRoleArn": d_node,
                    }
                )

        # One connector per AWS account globally; exclude self so an in-place edit of this
        # connector never conflicts with itself. Resolve the account exactly like
        # create_connection — verified STS account, else the stored accountId, else the
        # account embedded in the role ARN — so a legacy iam_role/oidc_role connector whose
        # stored accountId is NULL is still checked. exclude_connection_id exempts this row.
        resolved_account = (verified_account_id or "").strip() or (
            getattr(merged, "accountId", None) or ""
        ).strip() or (
            extract_account_id_from_role_arn((getattr(merged, "roleArn", None) or "").strip() or None)
            or ""
        ).strip()
        resolved_connection_type = getattr(existing, "type", "aws") or "aws"

        now = datetime.now(timezone.utc).replace(tzinfo=None).isoformat()
        async with self._create_lock:
            await self._raise_account_conflict(
                resolved_account or None,
                effective_org,
                existing.createdBy,
                connection_type=resolved_connection_type,
                exclude_connection_id=connection_id,
            )
            return await asyncio.to_thread(
                self._update_connection_sync,
                connection_id,
                merged,
                now,
                org_id,
                verified_account_id,
            )

    async def list_connections(
        self,
        user_email: Optional[str] = None,
        org_id: Optional[str] = None,
    ) -> List[Connection]:
        return await asyncio.to_thread(self._list_connections_sync, user_email, org_id)

    async def list_connections_public(
        self,
        user_email: Optional[str] = None,
        org_id: Optional[str] = None,
    ) -> List[ConnectionPublic]:
        conns = await self.list_connections(user_email, org_id=org_id)
        return [to_public_connection(c) for c in conns]

    async def delete_connection(
        self,
        connection_id: str,
        org_id: Optional[str] = None,
    ) -> bool:
        return await asyncio.to_thread(self._delete_connection_sync, connection_id, org_id)

    async def get_connection(
        self,
        connection_id: str,
        org_id: Optional[str] = None,
    ) -> Optional[Connection]:
        return await asyncio.to_thread(self._get_connection_sync, connection_id, org_id)

    async def get_connection_public(
        self,
        connection_id: str,
        org_id: Optional[str] = None,
    ) -> Optional[ConnectionPublic]:
        conn = await self.get_connection(connection_id, org_id=org_id)
        return to_public_connection(conn) if conn else None

    async def get_valid_connection(
        self,
        user_email: str,
        org_id: Optional[str] = None,
    ) -> Optional[Connection]:
        """Get the newest valid AWS connection for the user or organization."""
        connections = (
            await self.list_connections(user_email, org_id=org_id)
            if org_id is not None
            else await self.list_connections(user_email)
        )
        sorted_conns = sorted(
            connections,
            key=lambda x: x.lastUpdated or x.createdAt or "",
            reverse=True,
        )
        clean_org = (org_id or "").strip() or None
        for conn in sorted_conns:
            effective_conn = conn
            if clean_org and not (getattr(conn, "orgId", None) or "").strip():
                if hasattr(conn, "model_copy"):
                    effective_conn = conn.model_copy(update={"orgId": clean_org})
            test_kwargs: Dict[str, Any] = {"use_cache": True}
            if clean_org and not (getattr(effective_conn, "orgId", None) or "").strip():
                test_kwargs["org_id"] = clean_org
            is_valid, _, _ = await self.test_connection(effective_conn, **test_kwargs)
            if is_valid:
                return effective_conn
        return None

    async def get_connection_for_account(
        self,
        user_email: str,
        account_id: Optional[str] = None,
        org_id: Optional[str] = None,
    ) -> Optional[Connection]:
        """Strictly resolve the valid AWS connector matching `account_id` when supplied."""
        clean_acct = (account_id or "").strip()
        if not clean_acct:
            return (
                await self.get_valid_connection(user_email, org_id=org_id)
                if org_id is not None
                else await self.get_valid_connection(user_email)
            )

        engine_id = id(self.db.engine)
        norm_email = normalize_email(user_email)
        scope_key = (org_id or "").strip() or norm_email
        cache_key = (engine_id, scope_key, clean_acct)
        now_mono = time.monotonic()
        with _POOL_LOCK:
            cached = _ACCOUNT_CONN_CACHE.get(cache_key)
            if cached is not None:
                if cached[0] > now_mono:
                    _ACCOUNT_CONN_CACHE.move_to_end(cache_key)
                    return cached[1]
                _ACCOUNT_CONN_CACHE.pop(cache_key, None)

        connections = (
            await self.list_connections(user_email, org_id=org_id)
            if org_id is not None
            else await self.list_connections(user_email)
        )
        sorted_conns = sorted(
            connections,
            key=lambda x: x.lastUpdated or x.createdAt or "",
            reverse=True,
        )
        # Prioritize connectors whose stored accountId already matches clean_acct
        prioritized = sorted(
            sorted_conns,
            key=lambda x: 0 if getattr(x, "accountId", None) == clean_acct else 1,
        )
        clean_org = (org_id or "").strip() or None
        for conn in prioritized:
            effective_conn = conn
            if clean_org and not (getattr(conn, "orgId", None) or "").strip():
                if hasattr(conn, "model_copy"):
                    effective_conn = conn.model_copy(update={"orgId": clean_org})
            test_kwargs: Dict[str, Any] = {"use_cache": True}
            if clean_org and not (getattr(effective_conn, "orgId", None) or "").strip():
                test_kwargs["org_id"] = clean_org
            is_valid, _, verified_acct = await self.test_connection(effective_conn, **test_kwargs)
            if is_valid and verified_acct == clean_acct:
                with _POOL_LOCK:
                    _ACCOUNT_CONN_CACHE[cache_key] = (
                        time.monotonic() + _ACCOUNT_CONN_CACHE_TTL_SECONDS,
                        effective_conn,
                    )
                    _ACCOUNT_CONN_CACHE.move_to_end(cache_key)
                    while len(_ACCOUNT_CONN_CACHE) > _ACCOUNT_CONN_CACHE_MAX_ENTRIES:
                        _ACCOUNT_CONN_CACHE.popitem(last=False)
                return effective_conn
        return None

    @staticmethod
    def get_platform_catalog_connection() -> Optional[Connection]:
        """Optional read-only platform IAM fallback for global AWS catalog endpoints."""
        ak = os.getenv("TESSERAK_CATALOG_AWS_ACCESS_KEY_ID", "").strip()
        sk = os.getenv("TESSERAK_CATALOG_AWS_SECRET_ACCESS_KEY", "").strip()
        if not ak or not sk:
            return None
        region = os.getenv("TESSERAK_CATALOG_AWS_REGION", "us-east-1").strip() or "us-east-1"
        return Connection(
            id="platform_catalog",
            accessKey=ak,
            secretKey=sk,
            region=region,
            accountName="Platform Read-Only Catalog",
            type="aws",
            status="connected",
            createdAt="",
            createdBy="system",
            lastUpdated="",
        )

    async def get_catalog_connection(
        self,
        user_email: str,
        account_id: Optional[str] = None,
        org_id: Optional[str] = None,
    ) -> Optional[Connection]:
        """Resolve optional platform catalog IAM key first, else user/org's valid connector."""
        platform_conn = self.get_platform_catalog_connection()
        if platform_conn:
            return platform_conn
        if account_id:
            matched = (
                await self.get_connection_for_account(user_email, account_id, org_id=org_id)
                if org_id is not None
                else await self.get_connection_for_account(user_email, account_id)
            )
            if matched:
                return matched
        return (
            await self.get_valid_connection(user_email, org_id=org_id)
            if org_id is not None
            else await self.get_valid_connection(user_email)
        )

    async def get_aws_client(
        self,
        user_email: str,
        service: str = 'eks',
        region: Optional[str] = None,
        account_id: Optional[str] = None,
        org_id: Optional[str] = None,
    ) -> Optional[Any]:
        """Get a pooled boto3 client using valid credentials strictly scoped when `account_id` is given."""
        conn = (
            await self.get_connection_for_account(user_email, account_id, org_id=org_id)
            if org_id is not None
            else await self.get_connection_for_account(user_email, account_id)
        )
        if not conn:
            return None

        resolved = await self.resolve_credentials(
            conn,
            region=region or conn.region or "us-east-1",
            org_id=org_id or conn.orgId,
        )
        return get_boto_client(
            service,
            access_key=resolved.access_key,
            secret_key=resolved.secret_key,
            session_token=resolved.session_token,
            region=resolved.region,
            config=AWS_CLIENT_CONFIG,
        )

    async def get_active_connection(
        self,
        user_email: str,
        org_id: Optional[str] = None,
    ) -> Optional[Connection]:
        try:
            print(f"Debug: Getting active connection for user {user_email}")
            connections = (
                await self.list_connections(user_email, org_id=org_id)
                if org_id is not None
                else await self.list_connections(user_email)
            )
            if not connections:
                print("Debug: No connections found")
                return None

            # Sort connections by creation time (newest first)
            sorted_connections = sorted(
                connections,
                key=lambda x: datetime.fromisoformat(x.createdAt),
                reverse=True
            )
            
            print(f"Debug: Found active connection with ID {sorted_connections[0].id}")
            return sorted_connections[0]
        except Exception as e:
            print(f"Debug: Error getting active connection - {str(e)}")
            return None
