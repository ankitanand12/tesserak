from __future__ import annotations

import base64
import hashlib
import ipaddress
import os
import re
import threading
import time
import uuid
from typing import Any, Dict, Optional, Tuple
from urllib.parse import urlparse

import jwt
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from sqlalchemy.exc import IntegrityError

from db import DatabaseManager, SettingRecord, get_db

OIDC_KEY_SETTING_KEY = "aws_oidc_rsa_key_v1"
OIDC_AUDIENCE = "sts.amazonaws.com"
OIDC_SUBJECT_TEMPLATE = "org:<orgId>:aws:<accountId>"
_ACCOUNT_ID_RE = re.compile(r"^\d{12}$")

_KEY_LOCK = threading.RLock()
_KEY_CACHE: Dict[Tuple[int, str], Tuple[Any, str, Dict[str, Any]]] = {}


def _b64url_uint(value: int) -> str:
    if value < 0:
        raise ValueError("RSA integer component must be non-negative")
    byte_len = max(1, (value.bit_length() + 7) // 8)
    raw = value.to_bytes(byte_len, "big")
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")


def _compute_kid(public_key: Any) -> str:
    spki_der = public_key.public_bytes(
        encoding=serialization.Encoding.DER,
        format=serialization.PublicFormat.SubjectPublicKeyInfo,
    )
    return hashlib.sha256(spki_der).hexdigest()[:16]


def _build_jwk_from_private_key(private_key: Any) -> Tuple[str, Dict[str, Any]]:
    public_key = private_key.public_key()
    kid = _compute_kid(public_key)
    pub_numbers = public_key.public_numbers()
    jwk = {
        "kty": "RSA",
        "kid": kid,
        "use": "sig",
        "alg": "RS256",
        "n": _b64url_uint(pub_numbers.n),
        "e": _b64url_uint(pub_numbers.e),
    }
    return kid, jwk


def _load_rsa_private_key_from_pem(pem_str: str) -> Optional[Any]:
    clean = (pem_str or "").strip()
    if not clean:
        return None
    try:
        key = serialization.load_pem_private_key(clean.encode("utf-8"), password=None)
    except Exception:
        return None
    if not isinstance(key, rsa.RSAPrivateKey):
        return None
    return key


def _get_or_create_rsa_key(db: Optional[DatabaseManager] = None) -> Tuple[Any, str, Dict[str, Any]]:
    target_db = db or get_db()
    cache_key = (id(target_db.engine), target_db.database_url)

    with _KEY_LOCK:
        cached = _KEY_CACHE.get(cache_key)
        if cached is not None:
            return cached

        with target_db.session_scope() as session:
            row = session.get(SettingRecord, OIDC_KEY_SETTING_KEY)
            if row and row.value:
                decrypted = target_db.decrypt_str(row.value)
                loaded = _load_rsa_private_key_from_pem(decrypted)
                if loaded is not None:
                    kid, jwk = _build_jwk_from_private_key(loaded)
                    entry = (loaded, kid, jwk)
                    _KEY_CACHE[cache_key] = entry
                    return entry

        private_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        pem_bytes = private_key.private_bytes(
            encoding=serialization.Encoding.PEM,
            format=serialization.PrivateFormat.PKCS8,
            encryption_algorithm=serialization.NoEncryption(),
        )
        enc_val = target_db.encrypt_str(pem_bytes.decode("utf-8"))

        try:
            with target_db.session_scope() as session:
                existing = session.get(SettingRecord, OIDC_KEY_SETTING_KEY)
                if existing and existing.value:
                    loaded = _load_rsa_private_key_from_pem(target_db.decrypt_str(existing.value))
                    if loaded is not None:
                        kid, jwk = _build_jwk_from_private_key(loaded)
                        entry = (loaded, kid, jwk)
                        _KEY_CACHE[cache_key] = entry
                        return entry
                    existing.value = enc_val
                elif existing:
                    existing.value = enc_val
                else:
                    session.add(SettingRecord(key=OIDC_KEY_SETTING_KEY, value=enc_val))
        except IntegrityError:
            with target_db.session_scope() as session:
                row = session.get(SettingRecord, OIDC_KEY_SETTING_KEY)
                if row and row.value:
                    loaded = _load_rsa_private_key_from_pem(target_db.decrypt_str(row.value))
                    if loaded is not None:
                        kid, jwk = _build_jwk_from_private_key(loaded)
                        entry = (loaded, kid, jwk)
                        _KEY_CACHE[cache_key] = entry
                        return entry
            raise

        kid, jwk = _build_jwk_from_private_key(private_key)
        entry = (private_key, kid, jwk)
        _KEY_CACHE[cache_key] = entry
        return entry


def clear_oidc_key_cache() -> None:
    with _KEY_LOCK:
        _KEY_CACHE.clear()


def get_oidc_issuer_url() -> str:
    explicit = (os.getenv("TESSERAK_OIDC_ISSUER_URL") or "").strip()
    if explicit:
        return explicit.rstrip("/")

    raw_frontend = (os.getenv("FRONTEND_URL") or "").strip()
    if raw_frontend:
        for item in raw_frontend.split(","):
            candidate = item.strip()
            if candidate:
                return candidate.rstrip("/")

    return "http://localhost:8000"


def is_oidc_ready(issuer_url: Optional[str] = None) -> bool:
    raw = issuer_url if issuer_url is not None else get_oidc_issuer_url()
    clean = (raw or "").strip().rstrip("/")
    if not clean:
        return False
    parsed = urlparse(clean)
    if (parsed.scheme or "").lower() != "https":
        return False
    if parsed.username is not None or parsed.password is not None:
        return False
    if parsed.query or parsed.fragment:
        return False
    host = (parsed.hostname or "").strip().lower().rstrip(".")
    if not host:
        return False
    if host in {"localhost", "127.0.0.1", "0.0.0.0", "::1"}:
        return False
    if host.endswith(".local") or host.endswith(".localhost"):
        return False
    try:
        ip_obj = ipaddress.ip_address(host)
    except ValueError:
        ip_obj = None
    if ip_obj is not None and (ip_obj.is_loopback or ip_obj.is_unspecified or ip_obj.is_link_local):
        return False
    return True


def get_oidc_localhost_warning(issuer_url: Optional[str] = None) -> bool:
    return not is_oidc_ready(issuer_url)


def get_oidc_issuer_status(issuer_url: Optional[str] = None) -> Dict[str, Any]:
    clean_issuer = (
        issuer_url.strip().rstrip("/")
        if issuer_url is not None and issuer_url.strip()
        else get_oidc_issuer_url()
    )
    ready = is_oidc_ready(clean_issuer)
    return {
        "oidcIssuerUrl": clean_issuer,
        "oidcReady": ready,
        "oidcLocalhostWarning": not ready,
    }


def get_openid_configuration(issuer_url: Optional[str] = None) -> Dict[str, Any]:
    clean_issuer = (
        issuer_url.strip().rstrip("/")
        if issuer_url is not None and issuer_url.strip()
        else get_oidc_issuer_url()
    )
    return {
        "issuer": clean_issuer,
        "jwks_uri": f"{clean_issuer}/.well-known/jwks.json",
        "response_types_supported": ["id_token"],
        "subject_types_supported": ["public"],
        "id_token_signing_alg_values_supported": ["RS256"],
        "claims_supported": ["sub", "iss", "aud", "exp", "iat", "jti"],
    }


def get_jwks_document(db: Optional[DatabaseManager] = None) -> Dict[str, Any]:
    _, _, jwk = _get_or_create_rsa_key(db=db)
    return {"keys": [dict(jwk)]}


def build_oidc_subject(org_id: str, account_id: str) -> str:
    clean_org = (org_id or "").strip()
    clean_acct = (account_id or "").strip()
    if not clean_org:
        raise ValueError("org_id is required to build an OIDC subject")
    if not clean_acct:
        raise ValueError("account_id is required to build an OIDC subject")
    return f"org:{clean_org}:aws:{clean_acct}"


def mint_aws_web_identity_token(
    org_id: str,
    account_id: str,
    ttl_seconds: int = 300,
    *,
    db: Optional[DatabaseManager] = None,
    issuer_url: Optional[str] = None,
) -> str:
    clean_org = (org_id or "").strip()
    clean_acct = (account_id or "").strip()
    if not clean_org:
        raise ValueError("org_id is required to mint an AWS OIDC web identity token")
    if not _ACCOUNT_ID_RE.match(clean_acct):
        raise ValueError("A 12-digit target AWS account_id is required to mint an AWS OIDC web identity token")
    ttl = int(ttl_seconds)
    if ttl <= 0:
        raise ValueError("ttl_seconds must be positive")

    clean_issuer = (
        issuer_url.strip().rstrip("/")
        if issuer_url is not None and issuer_url.strip()
        else get_oidc_issuer_url()
    )
    private_key, kid, _ = _get_or_create_rsa_key(db=db)
    now = int(time.time())
    payload = {
        "iss": clean_issuer,
        "sub": build_oidc_subject(clean_org, clean_acct),
        "aud": OIDC_AUDIENCE,
        "iat": now,
        "exp": now + ttl,
        "jti": str(uuid.uuid4()),
    }
    token = jwt.encode(
        payload,
        private_key,
        algorithm="RS256",
        headers={"kid": kid},
    )
    return token.decode("utf-8") if isinstance(token, bytes) else token
