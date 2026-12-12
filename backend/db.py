from __future__ import annotations

import base64
import hashlib
import json
import os
import re
import secrets
import threading
import uuid
from contextlib import contextmanager
from datetime import datetime, timezone
from functools import lru_cache
from typing import Any, Dict, Generator, Optional

from cryptography.fernet import Fernet, InvalidToken
from dotenv import load_dotenv
from sqlalchemy import (
    Boolean,
    Column,
    DateTime,
    Float,
    ForeignKey,
    Integer,
    JSON,
    String,
    Text,
    UniqueConstraint,
    create_engine,
    inspect,
    text,
)
from sqlalchemy.engine import Engine
from sqlalchemy.orm import DeclarativeBase, Session, sessionmaker

load_dotenv()

_ORG_DEK_CACHE: Dict[tuple[int, str], Fernet] = {}
_ORG_DEK_LOCK = threading.RLock()
_SLUG_RE = re.compile(r"[^a-z0-9]+")


def _utcnow_naive() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


class Base(DeclarativeBase):
    pass


class OrganizationRecord(Base):
    __tablename__ = "organizations"

    id = Column(String(64), primary_key=True)
    slug = Column(String(128), nullable=False, unique=True, index=True)
    name = Column(String(255), nullable=False)
    account_type = Column(String(32), nullable=False, default="personal")
    dek_enc = Column(Text, nullable=False)
    created_by = Column(String(255), nullable=False, index=True)
    created_at = Column(DateTime, nullable=False, default=_utcnow_naive)
    updated_at = Column(DateTime, nullable=False, default=_utcnow_naive, onupdate=_utcnow_naive)


class OrgMembershipRecord(Base):
    __tablename__ = "org_memberships"

    org_id = Column(String(64), ForeignKey("organizations.id", ondelete="CASCADE"), primary_key=True)
    user_email = Column(String(255), primary_key=True, index=True)
    base_role = Column(String(32), nullable=False, default="owner")
    joined_at = Column(DateTime, nullable=False, default=_utcnow_naive)
    invited_by = Column(String(255), nullable=True)


class OrgInviteRecord(Base):
    __tablename__ = "org_invites"

    id = Column(String(64), primary_key=True)
    org_id = Column(String(64), ForeignKey("organizations.id", ondelete="CASCADE"), nullable=False, index=True)
    email = Column(String(255), nullable=False, index=True)
    base_role = Column(String(32), nullable=False, default="viewer")
    group_ids_json = Column(JSON, nullable=False, default=list)
    token_hash = Column(String(128), nullable=False, unique=True, index=True)
    status = Column(String(32), nullable=False, default="pending")
    invited_by = Column(String(255), nullable=False, default="")
    expires_at = Column(DateTime, nullable=False)
    created_at = Column(DateTime, nullable=False, default=_utcnow_naive)


class OrgGroupRecord(Base):
    __tablename__ = "org_groups"
    __table_args__ = (
        UniqueConstraint("org_id", "name", name="uq_org_group_org_name"),
    )

    id = Column(String(64), primary_key=True)
    org_id = Column(String(64), ForeignKey("organizations.id", ondelete="CASCADE"), nullable=False, index=True)
    name = Column(String(128), nullable=False)
    description = Column(Text, nullable=False, default="")
    created_at = Column(DateTime, nullable=False, default=_utcnow_naive)


class OrgGroupMemberRecord(Base):
    __tablename__ = "org_group_members"

    group_id = Column(String(64), ForeignKey("org_groups.id", ondelete="CASCADE"), primary_key=True)
    user_email = Column(String(255), primary_key=True, index=True)
    added_at = Column(DateTime, nullable=False, default=_utcnow_naive)


class OrgAccessPolicyRecord(Base):
    __tablename__ = "org_access_policies"
    __table_args__ = (
        UniqueConstraint("org_id", "name", name="uq_org_policy_org_name"),
    )

    id = Column(String(64), primary_key=True)
    org_id = Column(String(64), ForeignKey("organizations.id", ondelete="CASCADE"), nullable=False, index=True)
    name = Column(String(128), nullable=False)
    description = Column(Text, nullable=False, default="")
    rules_json = Column(JSON, nullable=False, default=list)
    created_at = Column(DateTime, nullable=False, default=_utcnow_naive)
    updated_at = Column(DateTime, nullable=False, default=_utcnow_naive, onupdate=_utcnow_naive)


class OrgPolicyBindingRecord(Base):
    __tablename__ = "org_policy_bindings"
    __table_args__ = (
        UniqueConstraint("org_id", "policy_id", "subject_type", "subject_id", name="uq_org_policy_binding"),
    )

    id = Column(String(64), primary_key=True)
    org_id = Column(String(64), ForeignKey("organizations.id", ondelete="CASCADE"), nullable=False, index=True)
    policy_id = Column(String(64), ForeignKey("org_access_policies.id", ondelete="CASCADE"), nullable=False, index=True)
    subject_type = Column(String(16), nullable=False)
    subject_id = Column(String(255), nullable=False, index=True)
    created_at = Column(DateTime, nullable=False, default=_utcnow_naive)


class SettingRecord(Base):
    __tablename__ = "app_settings"

    key = Column(String(128), primary_key=True)
    value = Column(Text, nullable=False)
    updated_at = Column(DateTime, nullable=False, default=_utcnow_naive, onupdate=_utcnow_naive)


class AwsCatalogCacheRecord(Base):
    __tablename__ = "aws_catalog_cache"

    cache_key = Column(String(128), primary_key=True)
    payload_json = Column(JSON, nullable=False)
    updated_at = Column(DateTime, nullable=False, default=_utcnow_naive, onupdate=_utcnow_naive)


class UserRecord(Base):
    __tablename__ = "users"

    email = Column(String(255), primary_key=True)
    password_hash = Column(Text, nullable=True)
    first_name = Column(String(128), nullable=False, default="")
    last_name = Column(String(128), nullable=False, default="")
    account_type = Column(String(32), nullable=False, default="individual")
    organization = Column(String(255), nullable=False, default="Individual Workspace")
    auth_provider = Column(String(32), nullable=False, default="email")
    mobile_country_code = Column(String(16), nullable=False, default="+1")
    mobile_number = Column(String(64), nullable=False, default="")
    avatar_url = Column(Text, nullable=True)
    default_org_id = Column(String(64), nullable=True)
    created_at = Column(Integer, nullable=False)
    updated_at = Column(DateTime, nullable=False, default=_utcnow_naive, onupdate=_utcnow_naive)


class UserIdentityLinkRecord(Base):
    __tablename__ = "user_identity_links"

    subject = Column(String(255), primary_key=True)
    user_email = Column(String(255), nullable=False, index=True)
    issuer = Column(String(512), nullable=False, default="")
    verified_at = Column(Float, nullable=False, default=0.0)
    created_at = Column(DateTime, nullable=False, default=_utcnow_naive)
    updated_at = Column(DateTime, nullable=False, default=_utcnow_naive, onupdate=_utcnow_naive)


class EmailVerificationRecord(Base):
    __tablename__ = "email_verifications"

    email = Column(String(255), primary_key=True)
    otp_hash = Column(String(255), nullable=False)
    pending_user_json = Column(JSON, nullable=False)
    expires_at = Column(Integer, nullable=False)
    attempts = Column(Integer, nullable=False, default=0)
    failures = Column(Integer, nullable=False, default=0)
    failures_window_start = Column(Integer, nullable=False, default=0)
    resend_available_at = Column(Integer, nullable=False, default=0)
    created_at = Column(Integer, nullable=False)
    updated_at = Column(DateTime, nullable=False, default=_utcnow_naive, onupdate=_utcnow_naive)


class AwsConnectionRecord(Base):
    __tablename__ = "aws_connections"
    __table_args__ = (
        UniqueConstraint("org_id", "type", "access_key", name="uq_aws_conn_org_type_key"),
    )

    id = Column(String(128), primary_key=True)
    org_id = Column(String(64), nullable=True, index=True)
    user_email = Column(String(255), nullable=False, index=True)
    account_name = Column(String(255), nullable=False)
    access_key = Column(String(128), nullable=False)
    secret_key_enc = Column(Text, nullable=False)
    region = Column(String(64), nullable=True)
    type = Column(String(32), nullable=False, default="aws")
    status = Column(String(32), nullable=False, default="connected")
    created_at = Column(String(64), nullable=False)
    last_updated = Column(String(64), nullable=False)
    auth_method = Column(
        String(32),
        nullable=False,
        default="access_key",
        server_default=text("'access_key'"),
    )
    role_arn = Column(String(512), nullable=True)
    external_id_enc = Column(Text, nullable=True)
    account_id = Column(String(32), nullable=True, index=True)
    cluster_role_arn = Column(String(512), nullable=True)
    node_role_arn = Column(String(512), nullable=True)
    permission_tier = Column(String(32), nullable=True)


class ClusterStateRecord(Base):
    __tablename__ = "cluster_states"
    __table_args__ = (
        UniqueConstraint("org_id", "cluster_name", name="uq_cluster_state_org_cluster"),
    )

    id = Column(Integer, primary_key=True, autoincrement=True)
    org_id = Column(String(64), nullable=True, index=True)
    user_email = Column(String(255), nullable=False, index=True)
    cluster_name = Column(String(255), nullable=False, index=True)
    last_updated = Column(String(64), nullable=False)
    state_json = Column(JSON, nullable=False)


class IntegrationRecord(Base):
    __tablename__ = "integrations"

    id = Column(String(64), primary_key=True)
    org_id = Column(String(64), nullable=True, index=True)
    user_email = Column(String(255), nullable=False, index=True)
    name = Column(String(255), nullable=False)
    provider = Column(String(64), nullable=False)
    category = Column(String(64), nullable=False)
    scope = Column(String(255), nullable=False, default="")
    endpoint = Column(String(512), nullable=True)
    credential_hint = Column(String(255), nullable=False, default="")
    status = Column(String(32), nullable=False, default="connected")
    last_checked_at = Column(String(64), nullable=False)
    latency_ms = Column(Integer, nullable=False, default=0)
    managed_by = Column(String(32), nullable=False, default="tesserak")
    metadata_json = Column(JSON, nullable=False, default=dict)
    secret_payload_enc = Column(Text, nullable=False, default="")
    created_at = Column(DateTime, nullable=False, default=_utcnow_naive)


class GuardrailRuleRecord(Base):
    __tablename__ = "guardrail_rules"

    org_id = Column(
        String(64),
        primary_key=True,
        nullable=False,
        default="",
        server_default=text("''"),
        index=True,
    )
    id = Column(String(64), primary_key=True)
    user_email = Column(
        String(255),
        nullable=False,
        default="",
        server_default=text("''"),
        index=True,
    )
    name = Column(String(255), nullable=False)
    description = Column(Text, nullable=False, default="")
    category = Column(String(64), nullable=False, default="Security")
    severity = Column(String(32), nullable=False, default="warn")
    enabled = Column(Boolean, nullable=False, default=True)
    threshold = Column(Float, nullable=True)
    violations = Column(Integer, nullable=False, default=0)
    updated_at = Column(String(64), nullable=False)
    sort_order = Column(Integer, nullable=False, default=0)


class ApprovalRecord(Base):
    __tablename__ = "approvals"

    id = Column(String(64), primary_key=True)
    org_id = Column(String(64), nullable=True, index=True)
    user_email = Column(String(255), nullable=False, index=True)
    resource_id = Column(String(64), nullable=False)
    resource_name = Column(String(255), nullable=False)
    resource_kind = Column(String(64), nullable=False)
    environment = Column(String(32), nullable=False)
    requested_by = Column(String(255), nullable=False)
    estimated_monthly_cost = Column(Float, nullable=False, default=0.0)
    triggered_rule = Column(String(255), nullable=False)
    reason = Column(Text, nullable=False)
    status = Column(String(32), nullable=False, default="pending")
    created_at = Column(String(64), nullable=False)
    decided_at = Column(String(64), nullable=True)
    comment = Column(Text, nullable=True)
    provision_spec_json = Column(JSON, nullable=True)


class PendingResourceRecord(Base):
    __tablename__ = "pending_resources"

    id = Column(String(64), primary_key=True)
    org_id = Column(String(64), nullable=True, index=True)
    user_email = Column(String(255), nullable=False, index=True)
    payload_json = Column(JSON, nullable=False)
    created_at = Column(String(64), nullable=False)


class PipelineRecord(Base):
    __tablename__ = "pipelines"

    id = Column(String(64), primary_key=True)
    org_id = Column(String(64), nullable=True, index=True)
    user_email = Column(String(255), nullable=False, index=True)
    name = Column(String(255), nullable=False)
    repository_url = Column(String(512), nullable=False)
    branch = Column(String(128), nullable=False, default="main")
    target_cluster = Column(String(255), nullable=False)
    namespace = Column(String(128), nullable=False, default="default")
    manifest_path = Column(String(512), nullable=False, default=".")
    dockerfile_path = Column(String(512), nullable=True)
    image_tag = Column(String(255), nullable=True)
    git_integration_id = Column(String(64), nullable=True)
    verified_remote_sha = Column(String(64), nullable=True)
    last_run_number = Column(Integer, nullable=False, default=0)
    status = Column(String(32), nullable=False, default="Ready")
    duration_sec = Column(Float, nullable=False, default=0.0)
    triggered_by = Column(String(255), nullable=False)
    last_run_at = Column(String(64), nullable=False)
    stages_json = Column(JSON, nullable=False, default=list)
    recent_runs_json = Column(JSON, nullable=False, default=list)
    created_at = Column(DateTime, nullable=False, default=_utcnow_naive)


class MetadataCacheRecord(Base):
    __tablename__ = "metadata_cache"

    cache_key = Column(String(128), primary_key=True)
    payload_json = Column(JSON, nullable=False)
    updated_at = Column(String(64), nullable=False)


class ClusterMutationRecord(Base):
    """Append-only record of Tesserak-initiated version changes to a cluster.

    Deliberately separate from `cluster_access_audit_logs`, which is shaped around
    access-entry mutations (principal ARN, policy ARN, scope type) and cannot
    carry a version pair. The change most likely to take a workload down was
    previously unrecorded; this is the record for it.

    Append-only by intent: no update or delete path exists. Written **before** the
    AWS call so a mutation that succeeds at AWS but fails afterwards is still
    attributable. `status` records how the attempt ended.
    """

    __tablename__ = "cluster_mutation_logs"

    id = Column(String(64), primary_key=True)
    org_id = Column(String(64), nullable=True, index=True)
    user_email = Column(String(255), nullable=False, index=True)
    account_id = Column(String(32), nullable=False)
    region = Column(String(64), nullable=False)
    cluster_name = Column(String(128), nullable=False, index=True)
    mutation_type = Column(String(32), nullable=False)  # cluster_upgrade | nodegroup_upgrade | rollback
    from_version = Column(String(16), nullable=False, default="")
    to_version = Column(String(16), nullable=False, default="")
    aws_update_id = Column(String(128), nullable=False, default="")
    status = Column(String(32), nullable=False)  # initiated | succeeded | failed
    detail = Column(Text, nullable=False, default="")
    created_at = Column(DateTime, nullable=False, default=_utcnow_naive, index=True)


class ClusterAccessAuditRecord(Base):
    """Persisted audit trail for Tesserak-initiated EKS access entry mutations."""

    __tablename__ = "cluster_access_audit_logs"

    id = Column(String(64), primary_key=True)
    org_id = Column(String(64), nullable=True, index=True)
    user_email = Column(String(255), nullable=False, index=True)
    account_id = Column(String(32), nullable=False)
    region = Column(String(64), nullable=False)
    cluster_name = Column(String(128), nullable=False, index=True)
    principal_arn = Column(String(512), nullable=False, default="")
    action = Column(String(32), nullable=False)
    policy_arn = Column(String(512), nullable=False, default="")
    scope_type = Column(String(32), nullable=False, default="")
    status = Column(String(32), nullable=False)
    detail = Column(Text, nullable=False, default="")
    created_at = Column(DateTime, nullable=False, default=_utcnow_naive, index=True)


def normalize_email(email: Optional[str]) -> str:
    return (email or "guest@tesserak.dev").strip().lower()


def _normalize_database_url(url: str) -> str:
    clean = (url or "").strip()
    if clean.startswith("postgres://"):
        clean = "postgresql://" + clean[len("postgres://") :]
    return clean


def _slugify_org_label(raw: str) -> str:
    slug = _SLUG_RE.sub("-", (raw or "").strip().lower()).strip("-")
    return (slug[:48].strip("-") or "workspace")


def _generate_unique_org_slug(session: Session, base_label: str) -> str:
    base = _slugify_org_label(base_label)
    candidate = base
    while session.query(OrganizationRecord.id).filter(OrganizationRecord.slug == candidate).first() is not None:
        suffix = secrets.token_hex(3)
        candidate = f"{base[:40].strip('-') or 'workspace'}-{suffix}"
    return candidate


_TENANT_TABLES = (
    "aws_connections",
    "cluster_states",
    "integrations",
    "guardrail_rules",
    "approvals",
    "pending_resources",
    "pipelines",
    "connector_terminal_sessions",
)


class DatabaseManager:
    def __init__(self, database_url: Optional[str] = None):
        raw_url = (database_url or os.getenv("DATABASE_URL") or "").strip()
        if not raw_url:
            raise RuntimeError(
                "DATABASE_URL environment variable must be set."
            )
        self.database_url = _normalize_database_url(raw_url)
        connect_args: Dict[str, Any] = {}
        if self.database_url.startswith("sqlite"):
            connect_args = {"check_same_thread": False}
        self.engine: Engine = create_engine(
            self.database_url,
            pool_pre_ping=True,
            json_serializer=lambda obj: json.dumps(obj, default=str),
            connect_args=connect_args,
        )
        self.SessionLocal = sessionmaker(
            bind=self.engine,
            autocommit=False,
            autoflush=False,
            expire_on_commit=False,
        )
        self._init_lock = threading.RLock()
        self._schema_ready = False
        self._initializing_schema = False
        self._in_migration = False
        self._cached_secret: Optional[bytes] = None
        self.invalidate_org_dek_cache()

    def init_schema(self) -> None:
        if self._schema_ready:
            return
        with self._init_lock:
            if self._schema_ready or self._initializing_schema:
                return
            self._initializing_schema = True
            try:
                Base.metadata.create_all(bind=self.engine)
                self._migrate_user_default_org_column()
                self._migrate_email_verification_columns()
                self.migrate_legacy_user_tenants()
                self._schema_ready = True
            finally:
                self._initializing_schema = False

    def _migrate_user_default_org_column(self) -> None:
        insp = inspect(self.engine)
        table_names = set(insp.get_table_names())
        if "users" in table_names:
            cols = {c["name"] for c in insp.get_columns("users")}
            if "default_org_id" not in cols:
                with self.engine.begin() as conn:
                    conn.execute(text('ALTER TABLE "users" ADD COLUMN default_org_id VARCHAR(64)'))
        if "user_identity_links" in table_names:
            link_cols = {c["name"] for c in insp.get_columns("user_identity_links")}
            if "verified_at" not in link_cols:
                with self.engine.begin() as conn:
                    conn.execute(
                        text('ALTER TABLE "user_identity_links" ADD COLUMN verified_at FLOAT NOT NULL DEFAULT 0.0')
                    )

    def _migrate_email_verification_columns(self) -> None:
        insp = inspect(self.engine)
        if "email_verifications" not in set(insp.get_table_names()):
            return
        cols = {c["name"] for c in insp.get_columns("email_verifications")}
        additions = (
            ("failures", "INTEGER NOT NULL DEFAULT 0"),
            ("failures_window_start", "INTEGER NOT NULL DEFAULT 0"),
        )
        for col_name, col_def in additions:
            if col_name not in cols:
                with self.engine.begin() as conn:
                    conn.execute(
                        text(f'ALTER TABLE "email_verifications" ADD COLUMN {col_name} {col_def}')
                    )

    @contextmanager
    def session_scope(self) -> Generator[Session, None, None]:
        self.init_schema()
        session = self.SessionLocal()
        try:
            yield session
            session.commit()
        except Exception:
            session.rollback()
            raise
        finally:
            session.close()

    def get_app_secret(self) -> bytes:
        env_secret = os.getenv("TESSERAK_SESSION_SECRET", "").strip()
        if env_secret:
            return env_secret.encode("utf-8")
        if self._cached_secret is not None:
            return self._cached_secret

        with self.session_scope() as session:
            row = session.get(SettingRecord, "session_secret")
            if row and row.value:
                self._cached_secret = row.value.strip().encode("utf-8")
                return self._cached_secret
            generated = secrets.token_hex(32)
            session.add(SettingRecord(key="session_secret", value=generated))
            self._cached_secret = generated.encode("utf-8")
            return self._cached_secret

    def _fernet(self) -> Fernet:
        digest = hashlib.sha256(self.get_app_secret()).digest()
        key = base64.urlsafe_b64encode(digest)
        return Fernet(key)

    def encrypt_str(self, plaintext: str) -> str:
        if plaintext is None:
            return ""
        token = self._fernet().encrypt(plaintext.encode("utf-8")).decode("ascii")
        return f"enc:v1:{token}"

    def decrypt_str(self, value: Optional[str]) -> str:
        if not value:
            return ""
        if not value.startswith("enc:v1:"):
            return value
        token = value[len("enc:v1:") :]
        try:
            return self._fernet().decrypt(token.encode("ascii")).decode("utf-8")
        except InvalidToken:
            return ""

    def encrypt_json(self, payload: Dict[str, Any]) -> str:
        if not payload:
            return ""
        return self.encrypt_str(json.dumps(payload, separators=(",", ":")))

    def decrypt_json(self, value: Optional[str]) -> Dict[str, Any]:
        raw = self.decrypt_str(value)
        if not raw:
            return {}
        try:
            data = json.loads(raw)
            return data if isinstance(data, dict) else {}
        except Exception:
            return {}

    def generate_wrapped_dek(self) -> str:
        raw_dek = Fernet.generate_key().decode("ascii")
        return self.encrypt_str(raw_dek)

    def invalidate_org_dek_cache(self, org_id: Optional[str] = None) -> None:
        eng_id = id(self.engine)
        with _ORG_DEK_LOCK:
            if org_id is not None:
                _ORG_DEK_CACHE.pop((eng_id, org_id.strip()), None)
                return
            for key in [k for k in _ORG_DEK_CACHE if k[0] == eng_id]:
                _ORG_DEK_CACHE.pop(key, None)

    def get_org_fernet(self, org_id: str) -> Fernet:
        clean_org_id = (org_id or "").strip()
        if not clean_org_id:
            raise ValueError("org_id is required for organization encryption")
        cache_key = (id(self.engine), clean_org_id)
        with _ORG_DEK_LOCK:
            cached = _ORG_DEK_CACHE.get(cache_key)
            if cached is not None:
                return cached

        with self.session_scope() as session:
            org = session.get(OrganizationRecord, clean_org_id)
            if not org or not org.dek_enc:
                raise ValueError(f"Organization not found or missing DEK: {clean_org_id}")
            wrapped = org.dek_enc

        plaintext_dek = self.decrypt_str(wrapped)
        if not plaintext_dek:
            raise ValueError(f"Failed to unwrap DEK for organization: {clean_org_id}")
        fernet = Fernet(plaintext_dek.encode("ascii"))
        with _ORG_DEK_LOCK:
            _ORG_DEK_CACHE[cache_key] = fernet
        return fernet

    def encrypt_org_str(self, org_id: str, plaintext: Optional[str]) -> str:
        if plaintext is None:
            return ""
        token = self.get_org_fernet(org_id).encrypt(plaintext.encode("utf-8")).decode("ascii")
        return f"enc:v2:{token}"

    def decrypt_org_str(self, org_id: Optional[str], value: Optional[str]) -> str:
        if not value:
            return ""
        if value.startswith("enc:v2:"):
            clean_org_id = (org_id or "").strip()
            if not clean_org_id:
                return ""
            token = value[len("enc:v2:") :]
            try:
                return self.get_org_fernet(clean_org_id).decrypt(token.encode("ascii")).decode("utf-8")
            except (InvalidToken, ValueError):
                return ""
        if value.startswith("enc:v1:"):
            return self.decrypt_str(value)
        return value

    def encrypt_org_json(self, org_id: str, payload: Dict[str, Any]) -> str:
        if not payload:
            return ""
        return self.encrypt_org_str(org_id, json.dumps(payload, separators=(",", ":")))

    def decrypt_org_json(self, org_id: Optional[str], value: Optional[str]) -> Dict[str, Any]:
        raw = self.decrypt_org_str(org_id, value)
        if not raw:
            return {}
        try:
            data = json.loads(raw)
            return data if isinstance(data, dict) else {}
        except Exception:
            return {}

    def migrate_legacy_user_tenants(self) -> None:
        with self._init_lock:
            if self._in_migration:
                return
            self._in_migration = True
            prev_init = self._initializing_schema
            self._initializing_schema = True
            try:
                Base.metadata.create_all(bind=self.engine)
                insp = inspect(self.engine)
                table_names = set(insp.get_table_names())

                # 1. Add missing org_id columns and indexes across all tenant tables
                for tbl in _TENANT_TABLES:
                    if tbl not in table_names:
                        continue
                    cols = {c["name"] for c in insp.get_columns(tbl)}
                    if "org_id" not in cols:
                        with self.engine.begin() as conn:
                            conn.execute(text(f'ALTER TABLE "{tbl}" ADD COLUMN org_id VARCHAR(64)'))
                    indexes = insp.get_indexes(tbl)
                    has_org_idx = any((ix.get("column_names") or []) == ["org_id"] for ix in indexes)
                    if not has_org_idx:
                        with self.engine.begin() as conn:
                            conn.execute(text(f'CREATE INDEX IF NOT EXISTS "ix_{tbl}_org_id" ON "{tbl}" (org_id)'))

                # 1b. Add Phase 1 AWS auth-method columns & indexes idempotently
                self._migrate_aws_connections_schema(insp, table_names)

                # 2. Gather distinct normalized user emails across UserRecord and all tenant tables
                distinct_emails: set[str] = set()
                with self.engine.connect() as conn:
                    if "users" in table_names:
                        for (em,) in conn.execute(
                            text("SELECT DISTINCT email FROM users WHERE email IS NOT NULL AND TRIM(email) != ''")
                        ):
                            distinct_emails.add(normalize_email(em))
                    for tbl in _TENANT_TABLES:
                        if tbl not in table_names:
                            continue
                        for (em,) in conn.execute(
                            text(
                                f'SELECT DISTINCT user_email FROM "{tbl}" '
                                "WHERE user_email IS NOT NULL AND TRIM(user_email) != ''"
                            )
                        ):
                            distinct_emails.add(normalize_email(em))
                        blank_row = conn.execute(
                            text(
                                f'SELECT 1 FROM "{tbl}" '
                                "WHERE org_id IS NULL AND (user_email IS NULL OR TRIM(user_email) = '') LIMIT 1"
                            )
                        ).first()
                        if blank_row:
                            distinct_emails.add(normalize_email(None))

                # 3. Ensure each user has a workspace + owner membership
                email_to_org_id: Dict[str, str] = {}
                session = self.SessionLocal()
                try:
                    for clean_email in sorted(distinct_emails):
                        org = ensure_user_workspace(clean_email, db=self, session=session)
                        email_to_org_id[clean_email] = org.id
                    session.commit()
                except Exception:
                    session.rollback()
                    raise
                finally:
                    session.close()

                # 4. Backfill org_id where NULL (and empty org_id with non-empty user_email on guardrail_rules)
                for tbl in _TENANT_TABLES:
                    if tbl not in table_names:
                        continue
                    with self.engine.begin() as conn:
                        if tbl == "guardrail_rules":
                            raw_emails = [
                                r[0]
                                for r in conn.execute(
                                    text(
                                        "SELECT DISTINCT user_email FROM guardrail_rules "
                                        "WHERE org_id IS NULL OR (org_id = '' AND user_email IS NOT NULL AND TRIM(user_email) != '')"
                                    )
                                ).fetchall()
                            ]
                        else:
                            raw_emails = [
                                r[0]
                                for r in conn.execute(
                                    text(f'SELECT DISTINCT user_email FROM "{tbl}" WHERE org_id IS NULL')
                                ).fetchall()
                            ]

                        for raw_em in raw_emails:
                            clean_em = normalize_email(raw_em)
                            target_org_id = email_to_org_id.get(clean_em)
                            if not target_org_id:
                                sess = self.SessionLocal()
                                try:
                                    org = ensure_user_workspace(clean_em, db=self, session=sess)
                                    sess.commit()
                                    target_org_id = org.id
                                    email_to_org_id[clean_em] = target_org_id
                                except Exception:
                                    sess.rollback()
                                    raise
                                finally:
                                    sess.close()

                            if raw_em is None:
                                conn.execute(
                                    text(f'UPDATE "{tbl}" SET org_id = :oid WHERE org_id IS NULL AND user_email IS NULL'),
                                    {"oid": target_org_id},
                                )
                            elif tbl == "guardrail_rules":
                                # Deduplicate only if a row with (target_org_id, id) already exists
                                conn.execute(
                                    text(
                                        "DELETE FROM guardrail_rules "
                                        "WHERE (org_id IS NULL OR org_id = '') AND user_email = :raw_em "
                                        "AND EXISTS (SELECT 1 FROM guardrail_rules g2 WHERE g2.org_id = :oid AND g2.id = guardrail_rules.id)"
                                    ),
                                    {"oid": target_org_id, "raw_em": raw_em},
                                )
                                conn.execute(
                                    text(
                                        "UPDATE guardrail_rules SET org_id = :oid "
                                        "WHERE (org_id IS NULL OR org_id = '') AND user_email = :raw_em"
                                    ),
                                    {"oid": target_org_id, "raw_em": raw_em},
                                )
                            else:
                                conn.execute(
                                    text(f'UPDATE "{tbl}" SET org_id = :oid WHERE org_id IS NULL AND user_email = :raw_em'),
                                    {"oid": target_org_id, "raw_em": raw_em},
                                )

                # 5. Re-encrypt enc:v1: secrets to enc:v2: using each row's org DEK
                master_fernet = self._fernet()
                for tbl, col in (
                    ("aws_connections", "secret_key_enc"),
                    ("aws_connections", "external_id_enc"),
                    ("integrations", "secret_payload_enc"),
                ):
                    if tbl not in table_names:
                        continue
                    with self.engine.begin() as conn:
                        rows = conn.execute(
                            text(
                                f'SELECT id, org_id, "{col}" FROM "{tbl}" '
                                f"WHERE org_id IS NOT NULL AND org_id != '' AND \"{col}\" LIKE 'enc:v1:%'"
                            )
                        ).fetchall()
                        for row_id, row_org_id, enc_val in rows:
                            token = enc_val[len("enc:v1:") :]
                            try:
                                plaintext = master_fernet.decrypt(token.encode("ascii")).decode("utf-8")
                            except InvalidToken:
                                continue
                            new_enc = self.encrypt_org_str(row_org_id, plaintext)
                            conn.execute(
                                text(f'UPDATE "{tbl}" SET "{col}" = :new_enc WHERE id = :id'),
                                {"new_enc": new_enc, "id": row_id},
                            )

                # 6. Dialect-branched constraint migration (PostgreSQL vs SQLite)
                insp = inspect(self.engine)
                dialect = self.engine.dialect.name
                if dialect == "postgresql":
                    self._migrate_constraints_postgresql(insp, table_names)
                elif dialect == "sqlite":
                    self._migrate_constraints_sqlite(insp, table_names)
            finally:
                self._in_migration = False
                self._initializing_schema = prev_init

    def _migrate_aws_connections_schema(self, insp: Any, table_names: set[str]) -> None:
        if "aws_connections" not in table_names:
            return
        cols = {c["name"] for c in insp.get_columns("aws_connections")}
        column_ddl = (
            ("auth_method", "VARCHAR(32) NOT NULL DEFAULT 'access_key'"),
            ("role_arn", "VARCHAR(512)"),
            ("external_id_enc", "TEXT"),
            ("account_id", "VARCHAR(32)"),
            ("cluster_role_arn", "VARCHAR(512)"),
            ("node_role_arn", "VARCHAR(512)"),
            ("permission_tier", "VARCHAR(32)"),
        )
        for col_name, col_def in column_ddl:
            if col_name not in cols:
                with self.engine.begin() as conn:
                    conn.execute(text(f'ALTER TABLE "aws_connections" ADD COLUMN {col_name} {col_def}'))
        indexes = insp.get_indexes("aws_connections")
        has_acct_idx = any((ix.get("column_names") or []) == ["account_id"] for ix in indexes)
        if not has_acct_idx:
            with self.engine.begin() as conn:
                conn.execute(
                    text('CREATE INDEX IF NOT EXISTS "ix_aws_connections_account_id" ON "aws_connections" (account_id)')
                )

    def _migrate_constraints_postgresql(self, insp: Any, table_names: set[str]) -> None:
        with self.engine.begin() as conn:
            if "aws_connections" in table_names:
                uqs = insp.get_unique_constraints("aws_connections")
                uq_names = {u.get("name") for u in uqs if u.get("name")}
                has_org_uq = any((u.get("column_names") or []) == ["org_id", "type", "access_key"] for u in uqs)
                if "uq_aws_conn_user_type_key" in uq_names:
                    conn.execute(text("ALTER TABLE aws_connections DROP CONSTRAINT IF EXISTS uq_aws_conn_user_type_key"))
                if not has_org_uq and "uq_aws_conn_org_type_key" not in uq_names:
                    conn.execute(
                        text(
                            "ALTER TABLE aws_connections ADD CONSTRAINT uq_aws_conn_org_type_key "
                            "UNIQUE (org_id, type, access_key)"
                        )
                    )

            if "cluster_states" in table_names:
                uqs = insp.get_unique_constraints("cluster_states")
                uq_names = {u.get("name") for u in uqs if u.get("name")}
                has_org_uq = any((u.get("column_names") or []) == ["org_id", "cluster_name"] for u in uqs)
                if "uq_cluster_state_user_cluster" in uq_names:
                    conn.execute(text("ALTER TABLE cluster_states DROP CONSTRAINT IF EXISTS uq_cluster_state_user_cluster"))
                if not has_org_uq and "uq_cluster_state_org_cluster" not in uq_names:
                    conn.execute(
                        text(
                            "ALTER TABLE cluster_states ADD CONSTRAINT uq_cluster_state_org_cluster "
                            "UNIQUE (org_id, cluster_name)"
                        )
                    )

            if "guardrail_rules" in table_names:
                pk = insp.get_pk_constraint("guardrail_rules")
                pk_cols = list(pk.get("constrained_columns") or [])
                conn.execute(text("UPDATE guardrail_rules SET user_email = '' WHERE user_email IS NULL"))
                conn.execute(text("ALTER TABLE guardrail_rules ALTER COLUMN user_email SET DEFAULT ''"))
                if pk_cols != ["org_id", "id"]:
                    conn.execute(text("UPDATE guardrail_rules SET org_id = '' WHERE org_id IS NULL"))
                    conn.execute(text("ALTER TABLE guardrail_rules ALTER COLUMN org_id SET NOT NULL"))
                    conn.execute(text("ALTER TABLE guardrail_rules ALTER COLUMN org_id SET DEFAULT ''"))
                    pk_name = pk.get("name") or "guardrail_rules_pkey"
                    safe_pk_name = str(pk_name).replace('"', '""')
                    conn.execute(text(f'ALTER TABLE guardrail_rules DROP CONSTRAINT IF EXISTS "{safe_pk_name}"'))
                    conn.execute(
                        text("ALTER TABLE guardrail_rules ADD CONSTRAINT guardrail_rules_pkey PRIMARY KEY (org_id, id)")
                    )

    def _migrate_constraints_sqlite(self, insp: Any, table_names: set[str]) -> None:
        if "aws_connections" in table_names:
            uqs = insp.get_unique_constraints("aws_connections")
            has_legacy_uq = any(
                u.get("name") == "uq_aws_conn_user_type_key"
                or (u.get("column_names") or []) == ["user_email", "type", "access_key"]
                for u in uqs
            )
            has_org_uq = any((u.get("column_names") or []) == ["org_id", "type", "access_key"] for u in uqs)
            if has_legacy_uq or not has_org_uq:
                with self.engine.begin() as conn:
                    conn.execute(text("DROP TABLE IF EXISTS aws_connections_new"))
                    conn.execute(
                        text(
                            """
                            CREATE TABLE aws_connections_new (
                                id VARCHAR(128) NOT NULL,
                                org_id VARCHAR(64),
                                user_email VARCHAR(255) NOT NULL,
                                account_name VARCHAR(255) NOT NULL,
                                access_key VARCHAR(128) NOT NULL,
                                secret_key_enc TEXT NOT NULL,
                                region VARCHAR(64),
                                type VARCHAR(32) NOT NULL,
                                status VARCHAR(32) NOT NULL,
                                created_at VARCHAR(64) NOT NULL,
                                last_updated VARCHAR(64) NOT NULL,
                                auth_method VARCHAR(32) NOT NULL DEFAULT 'access_key',
                                role_arn VARCHAR(512),
                                external_id_enc TEXT,
                                account_id VARCHAR(32),
                                cluster_role_arn VARCHAR(512),
                                node_role_arn VARCHAR(512),
                                permission_tier VARCHAR(32),
                                PRIMARY KEY (id),
                                CONSTRAINT uq_aws_conn_org_type_key UNIQUE (org_id, type, access_key)
                            )
                            """
                        )
                    )
                    conn.execute(
                        text(
                            """
                            INSERT INTO aws_connections_new (
                                id, org_id, user_email, account_name, access_key,
                                secret_key_enc, region, type, status, created_at, last_updated,
                                auth_method, role_arn, external_id_enc, account_id,
                                cluster_role_arn, node_role_arn, permission_tier
                            )
                            SELECT
                                id, org_id, user_email, account_name, access_key,
                                secret_key_enc, region, type, status, created_at, last_updated,
                                COALESCE(NULLIF(TRIM(auth_method), ''), 'access_key'),
                                role_arn, external_id_enc, account_id,
                                cluster_role_arn, node_role_arn, permission_tier
                            FROM aws_connections
                            """
                        )
                    )
                    conn.execute(text("DROP TABLE aws_connections"))
                    conn.execute(text("ALTER TABLE aws_connections_new RENAME TO aws_connections"))
                    conn.execute(text("CREATE INDEX IF NOT EXISTS ix_aws_connections_org_id ON aws_connections (org_id)"))
                    conn.execute(text("CREATE INDEX IF NOT EXISTS ix_aws_connections_user_email ON aws_connections (user_email)"))
                    conn.execute(text("CREATE INDEX IF NOT EXISTS ix_aws_connections_account_id ON aws_connections (account_id)"))

        if "cluster_states" in table_names:
            uqs = insp.get_unique_constraints("cluster_states")
            has_legacy_uq = any(
                u.get("name") == "uq_cluster_state_user_cluster"
                or (u.get("column_names") or []) == ["user_email", "cluster_name"]
                for u in uqs
            )
            has_org_uq = any((u.get("column_names") or []) == ["org_id", "cluster_name"] for u in uqs)
            if has_legacy_uq or not has_org_uq:
                with self.engine.begin() as conn:
                    conn.execute(text("DROP TABLE IF EXISTS cluster_states_new"))
                    conn.execute(
                        text(
                            """
                            CREATE TABLE cluster_states_new (
                                id INTEGER NOT NULL PRIMARY KEY AUTOINCREMENT,
                                org_id VARCHAR(64),
                                user_email VARCHAR(255) NOT NULL,
                                cluster_name VARCHAR(255) NOT NULL,
                                last_updated VARCHAR(64) NOT NULL,
                                state_json JSON NOT NULL,
                                CONSTRAINT uq_cluster_state_org_cluster UNIQUE (org_id, cluster_name)
                            )
                            """
                        )
                    )
                    conn.execute(
                        text(
                            """
                            INSERT INTO cluster_states_new (
                                id, org_id, user_email, cluster_name, last_updated, state_json
                            )
                            SELECT
                                id, org_id, user_email, cluster_name, last_updated, state_json
                            FROM cluster_states
                            """
                        )
                    )
                    conn.execute(text("DROP TABLE cluster_states"))
                    conn.execute(text("ALTER TABLE cluster_states_new RENAME TO cluster_states"))
                    conn.execute(text("CREATE INDEX IF NOT EXISTS ix_cluster_states_org_id ON cluster_states (org_id)"))
                    conn.execute(text("CREATE INDEX IF NOT EXISTS ix_cluster_states_user_email ON cluster_states (user_email)"))
                    conn.execute(text("CREATE INDEX IF NOT EXISTS ix_cluster_states_cluster_name ON cluster_states (cluster_name)"))

        if "guardrail_rules" in table_names:
            pk = insp.get_pk_constraint("guardrail_rules")
            pk_cols = list(pk.get("constrained_columns") or [])
            if pk_cols != ["org_id", "id"]:
                with self.engine.begin() as conn:
                    conn.execute(text("DROP TABLE IF EXISTS guardrail_rules_new"))
                    conn.execute(
                        text(
                            """
                            CREATE TABLE guardrail_rules_new (
                                org_id VARCHAR(64) NOT NULL DEFAULT '',
                                id VARCHAR(64) NOT NULL,
                                user_email VARCHAR(255) NOT NULL DEFAULT '',
                                name VARCHAR(255) NOT NULL,
                                description TEXT NOT NULL,
                                category VARCHAR(64) NOT NULL,
                                severity VARCHAR(32) NOT NULL,
                                enabled BOOLEAN NOT NULL,
                                threshold FLOAT,
                                violations INTEGER NOT NULL,
                                updated_at VARCHAR(64) NOT NULL,
                                sort_order INTEGER NOT NULL,
                                PRIMARY KEY (org_id, id)
                            )
                            """
                        )
                    )
                    conn.execute(
                        text(
                            """
                            INSERT INTO guardrail_rules_new (
                                org_id, id, user_email, name, description, category,
                                severity, enabled, threshold, violations, updated_at, sort_order
                            )
                            SELECT
                                COALESCE(org_id, ''), id, COALESCE(user_email, ''), name, description, category,
                                severity, enabled, threshold, violations, updated_at, sort_order
                            FROM guardrail_rules
                            """
                        )
                    )
                    conn.execute(text("DROP TABLE guardrail_rules"))
                    conn.execute(text("ALTER TABLE guardrail_rules_new RENAME TO guardrail_rules"))
                    conn.execute(text("CREATE INDEX IF NOT EXISTS ix_guardrail_rules_org_id ON guardrail_rules (org_id)"))
                    conn.execute(text("CREATE INDEX IF NOT EXISTS ix_guardrail_rules_user_email ON guardrail_rules (user_email)"))


def _ensure_workspace_in_session(
    session: Session,
    db_mgr: DatabaseManager,
    user_email: str,
    *,
    account_type: Optional[str] = None,
    org_name: Optional[str] = None,
) -> OrganizationRecord:
    clean_email = normalize_email(user_email)
    existing = (
        session.query(OrganizationRecord)
        .join(OrgMembershipRecord, OrgMembershipRecord.org_id == OrganizationRecord.id)
        .filter(OrgMembershipRecord.user_email == clean_email)
        .order_by(OrgMembershipRecord.joined_at.asc(), OrganizationRecord.created_at.asc())
        .first()
    )
    if existing is not None:
        return existing

    user_row = session.get(UserRecord, clean_email)
    if account_type == "organization":
        resolved_type = "organization"
    elif account_type in ("personal", "individual"):
        resolved_type = "personal"
    elif user_row and user_row.account_type == "organization":
        resolved_type = "organization"
    else:
        resolved_type = "personal"

    candidate_name = (org_name or "").strip()
    if not candidate_name and user_row:
        raw_org = (user_row.organization or "").strip()
        if resolved_type == "organization" or (raw_org and raw_org != "Individual Workspace"):
            candidate_name = raw_org

    if resolved_type == "organization":
        final_name = candidate_name or "Team Workspace"
        slug_base = final_name
    else:
        final_name = (
            candidate_name
            if (candidate_name and candidate_name != "Individual Workspace")
            else "Personal Workspace"
        )
        local_part = clean_email.split("@")[0] if "@" in clean_email else clean_email
        slug_base = f"{local_part}-personal"

    unique_slug = _generate_unique_org_slug(session, slug_base)
    org = OrganizationRecord(
        id=str(uuid.uuid4()),
        slug=unique_slug,
        name=final_name,
        account_type=resolved_type,
        dek_enc=db_mgr.generate_wrapped_dek(),
        created_by=clean_email,
    )
    session.add(org)
    session.flush()
    session.add(
        OrgMembershipRecord(
            org_id=org.id,
            user_email=clean_email,
            base_role="owner",
            invited_by=clean_email,
        )
    )
    session.flush()
    return org


def ensure_user_workspace(
    user_email: str,
    *,
    account_type: Optional[str] = None,
    org_name: Optional[str] = None,
    db: Optional[DatabaseManager] = None,
    session: Optional[Session] = None,
) -> OrganizationRecord:
    db_mgr = db or get_db()
    if session is not None:
        return _ensure_workspace_in_session(
            session,
            db_mgr,
            user_email,
            account_type=account_type,
            org_name=org_name,
        )
    with db_mgr.session_scope() as scoped_session:
        return _ensure_workspace_in_session(
            scoped_session,
            db_mgr,
            user_email,
            account_type=account_type,
            org_name=org_name,
        )


@lru_cache(maxsize=1)
def get_db() -> DatabaseManager:
    db = DatabaseManager()
    db.init_schema()
    return db
