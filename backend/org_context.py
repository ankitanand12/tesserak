from __future__ import annotations

import asyncio
from dataclasses import dataclass
from datetime import datetime, timezone
import logging
import re
import threading
from typing import Any, Dict, List, Literal, Optional, Set, Tuple

from cryptography.fernet import InvalidToken
from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel, Field
from sqlalchemy import inspect, text
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

import auth
import connections
from db import (
    ApprovalRecord,
    AwsConnectionRecord,
    ClusterStateRecord,
    DatabaseManager,
    GuardrailRuleRecord,
    IntegrationRecord,
    OrgAccessPolicyRecord,
    OrgGroupMemberRecord,
    OrgGroupRecord,
    OrgInviteRecord,
    OrgMembershipRecord,
    OrgPolicyBindingRecord,
    OrganizationRecord,
    PendingResourceRecord,
    PipelineRecord,
    UserRecord,
    _TENANT_TABLES,
    _generate_unique_org_slug,
    _slugify_org_label,
    ensure_user_workspace,
    get_db,
    normalize_email,
)
import resources_service

logger = logging.getLogger("tesserak.org_context")

router = APIRouter(tags=["Organizations"])

_SLUG_CLEAN_RE = re.compile(r"^[a-z0-9](?:[a-z0-9-]{0,126}[a-z0-9])?$")

_RECONCILED_SUB_IDENTITIES: Set[Tuple[int, str, str, str]] = set()
_RECONCILED_SUB_LOCK = threading.Lock()
_RECONCILE_INFLIGHT_LOCKS: Dict[Tuple[int, str, str, str], threading.Lock] = {}
_RECONCILED_CACHE_MAX_ENTRIES = 10_000


def _reconcile_identity_key(
    db_mgr: DatabaseManager,
    legacy_sub: str,
    clean_email: str,
) -> Tuple[int, str, str, str]:
    eng = getattr(db_mgr, "engine", None)
    scope_id = id(eng) if eng is not None else id(db_mgr)
    return (scope_id, str(getattr(db_mgr, "database_url", "")), legacy_sub, clean_email)


def clear_reconciled_sub_cache() -> None:
    with _RECONCILED_SUB_LOCK:
        _RECONCILED_SUB_IDENTITIES.clear()
        _RECONCILE_INFLIGHT_LOCKS.clear()


def _reencrypt_org_secret(
    db_mgr: DatabaseManager,
    source_org_id: str,
    target_org_id: str,
    value: Optional[str],
) -> Optional[str]:
    if not value:
        return value
    if value.startswith("enc:v2:"):
        token = value[len("enc:v2:") :]
        try:
            plaintext = db_mgr.get_org_fernet(source_org_id).decrypt(token.encode("ascii")).decode("utf-8")
        except (InvalidToken, ValueError):
            return value
        return db_mgr.encrypt_org_str(target_org_id, plaintext)
    if value.startswith("enc:v1:"):
        plaintext = db_mgr.decrypt_str(value)
        if plaintext:
            return db_mgr.encrypt_org_str(target_org_id, plaintext)
        return value
    return value


def reconcile_legacy_sub_identity(
    db_mgr: DatabaseManager,
    raw_sub: str,
    verified_email: str,
) -> bool:
    raw_sub_clean = (raw_sub or "").strip()
    verified_email_clean = (verified_email or "").strip()
    if not raw_sub_clean or not verified_email_clean:
        return False

    legacy_sub = normalize_email(raw_sub_clean)
    clean_email = normalize_email(verified_email_clean)
    if not legacy_sub or not clean_email or legacy_sub == clean_email or "|" not in legacy_sub:
        return False

    reconcile_key = _reconcile_identity_key(db_mgr, legacy_sub, clean_email)
    with _RECONCILED_SUB_LOCK:
        if reconcile_key in _RECONCILED_SUB_IDENTITIES:
            return False
        identity_lock = _RECONCILE_INFLIGHT_LOCKS.setdefault(reconcile_key, threading.Lock())

    with identity_lock:
        with _RECONCILED_SUB_LOCK:
            if reconcile_key in _RECONCILED_SUB_IDENTITIES:
                return False

        # Pre-warm source and target org Fernet DEKs before acquiring any write lock
        # so SQLite never hits nested session_scope() write-lock contention.
        prewarm_ids: Optional[Tuple[str, str]] = None
        with db_mgr.session_scope() as read_session:
            pre_legacy = (
                read_session.query(OrganizationRecord.id)
                .join(OrgMembershipRecord, OrgMembershipRecord.org_id == OrganizationRecord.id)
                .filter(
                    OrgMembershipRecord.user_email == legacy_sub,
                    OrganizationRecord.account_type == "personal",
                )
                .order_by(OrgMembershipRecord.joined_at.asc(), OrganizationRecord.created_at.asc())
                .first()
            )
            pre_email = (
                read_session.query(OrganizationRecord.id)
                .join(OrgMembershipRecord, OrgMembershipRecord.org_id == OrganizationRecord.id)
                .filter(
                    OrgMembershipRecord.user_email == clean_email,
                    OrganizationRecord.account_type == "personal",
                )
                .order_by(OrgMembershipRecord.joined_at.asc(), OrganizationRecord.created_at.asc())
                .first()
            )
            if pre_legacy and pre_email and pre_legacy[0] != pre_email[0]:
                prewarm_ids = (pre_legacy[0], pre_email[0])

        if prewarm_ids is not None:
            db_mgr.get_org_fernet(prewarm_ids[0])
            db_mgr.get_org_fernet(prewarm_ids[1])

        changed = False
        source_org_to_invalidate: Optional[str] = None
        affected_org_ids: Set[str] = set()

        with db_mgr.session_scope() as session:
            table_names = set(inspect(db_mgr.engine).get_table_names())

            legacy_personal = (
                session.query(OrganizationRecord)
                .join(OrgMembershipRecord, OrgMembershipRecord.org_id == OrganizationRecord.id)
                .filter(
                    OrgMembershipRecord.user_email == legacy_sub,
                    OrganizationRecord.account_type == "personal",
                )
                .order_by(OrgMembershipRecord.joined_at.asc(), OrganizationRecord.created_at.asc())
                .first()
            )
            email_personal = (
                session.query(OrganizationRecord)
                .join(OrgMembershipRecord, OrgMembershipRecord.org_id == OrganizationRecord.id)
                .filter(
                    OrgMembershipRecord.user_email == clean_email,
                    OrganizationRecord.account_type == "personal",
                )
                .order_by(OrgMembershipRecord.joined_at.asc(), OrganizationRecord.created_at.asc())
                .first()
            )

            # Case A: Upgrade legacy sub-keyed personal workspace in place
            if legacy_personal is not None and email_personal is None:
                changed = True
                affected_org_ids.add(legacy_personal.id)
                legacy_personal.created_by = clean_email

                sub_full_slug = _slugify_org_label(legacy_sub)
                sub_prefix = sub_full_slug[:40].strip("-")
                if legacy_personal.slug == sub_full_slug or (
                    sub_prefix and legacy_personal.slug.startswith(sub_prefix)
                ):
                    local_part = clean_email.split("@")[0] if "@" in clean_email else clean_email
                    legacy_personal.slug = _generate_unique_org_slug(session, f"{local_part}-personal")

                legacy_mem = (
                    session.query(OrgMembershipRecord)
                    .filter(
                        OrgMembershipRecord.org_id == legacy_personal.id,
                        OrgMembershipRecord.user_email == legacy_sub,
                    )
                    .first()
                )
                email_mem = (
                    session.query(OrgMembershipRecord)
                    .filter(
                        OrgMembershipRecord.org_id == legacy_personal.id,
                        OrgMembershipRecord.user_email == clean_email,
                    )
                    .first()
                )
                if legacy_mem is not None:
                    if email_mem is None:
                        legacy_mem.user_email = clean_email
                        if legacy_mem.invited_by == legacy_sub:
                            legacy_mem.invited_by = clean_email
                    else:
                        if legacy_mem.base_role == "owner" and email_mem.base_role != "owner":
                            email_mem.base_role = "owner"
                        session.delete(legacy_mem)

                for model in (
                    AwsConnectionRecord,
                    ClusterStateRecord,
                    IntegrationRecord,
                    GuardrailRuleRecord,
                    PendingResourceRecord,
                ):
                    session.query(model).filter(
                        model.org_id == legacy_personal.id,
                        model.user_email == legacy_sub,
                    ).update({model.user_email: clean_email}, synchronize_session=False)

                session.query(ApprovalRecord).filter(
                    ApprovalRecord.org_id == legacy_personal.id,
                    ApprovalRecord.user_email == legacy_sub,
                ).update({ApprovalRecord.user_email: clean_email}, synchronize_session=False)
                session.query(ApprovalRecord).filter(
                    ApprovalRecord.org_id == legacy_personal.id,
                    ApprovalRecord.requested_by == legacy_sub,
                ).update({ApprovalRecord.requested_by: clean_email}, synchronize_session=False)

                session.query(PipelineRecord).filter(
                    PipelineRecord.org_id == legacy_personal.id,
                    PipelineRecord.user_email == legacy_sub,
                ).update({PipelineRecord.user_email: clean_email}, synchronize_session=False)
                session.query(PipelineRecord).filter(
                    PipelineRecord.org_id == legacy_personal.id,
                    PipelineRecord.triggered_by == legacy_sub,
                ).update({PipelineRecord.triggered_by: clean_email}, synchronize_session=False)

                if "connector_terminal_sessions" in table_names:
                    session.execute(
                        text(
                            "UPDATE connector_terminal_sessions "
                            "SET user_email = :clean WHERE org_id = :oid AND user_email = :legacy"
                        ),
                        {"clean": clean_email, "oid": legacy_personal.id, "legacy": legacy_sub},
                    )
                session.flush()

            # Case B: Merge legacy sub-keyed personal workspace into existing email personal workspace
            elif (
                legacy_personal is not None
                and email_personal is not None
                and legacy_personal.id != email_personal.id
            ):
                changed = True
                source_org_id = legacy_personal.id
                target_org_id = email_personal.id
                source_org_to_invalidate = source_org_id
                affected_org_ids.update((source_org_id, target_org_id))

                # Ensure DEKs are available even if created concurrently after prewarm
                db_mgr.get_org_fernet(source_org_id)
                db_mgr.get_org_fernet(target_org_id)

                # 1. AwsConnectionRecord (dedupe by (target_org_id, type, access_key), re-encrypt secrets)
                target_conn_keys = {
                    (r[0], r[1])
                    for r in session.query(AwsConnectionRecord.type, AwsConnectionRecord.access_key)
                    .filter(AwsConnectionRecord.org_id == target_org_id)
                    .all()
                }
                for conn_row in (
                    session.query(AwsConnectionRecord)
                    .filter(AwsConnectionRecord.org_id == source_org_id)
                    .all()
                ):
                    key_pair = (conn_row.type, conn_row.access_key)
                    if key_pair in target_conn_keys:
                        session.delete(conn_row)
                    else:
                        conn_row.secret_key_enc = (
                            _reencrypt_org_secret(db_mgr, source_org_id, target_org_id, conn_row.secret_key_enc)
                            or ""
                        )
                        conn_row.external_id_enc = _reencrypt_org_secret(
                            db_mgr, source_org_id, target_org_id, conn_row.external_id_enc
                        )
                        conn_row.org_id = target_org_id
                        conn_row.user_email = clean_email
                        target_conn_keys.add(key_pair)
                session.flush()

                # 2. ClusterStateRecord (dedupe by (target_org_id, cluster_name))
                target_clusters = {
                    r[0]
                    for r in session.query(ClusterStateRecord.cluster_name)
                    .filter(ClusterStateRecord.org_id == target_org_id)
                    .all()
                }
                for cs_row in (
                    session.query(ClusterStateRecord)
                    .filter(ClusterStateRecord.org_id == source_org_id)
                    .all()
                ):
                    if cs_row.cluster_name in target_clusters:
                        session.delete(cs_row)
                    else:
                        cs_row.org_id = target_org_id
                        cs_row.user_email = clean_email
                        target_clusters.add(cs_row.cluster_name)
                session.flush()

                # 3. IntegrationRecord (re-encrypt secret_payload_enc)
                for int_row in (
                    session.query(IntegrationRecord)
                    .filter(IntegrationRecord.org_id == source_org_id)
                    .all()
                ):
                    int_row.secret_payload_enc = (
                        _reencrypt_org_secret(db_mgr, source_org_id, target_org_id, int_row.secret_payload_enc)
                        or ""
                    )
                    int_row.org_id = target_org_id
                    int_row.user_email = clean_email

                # 4. ApprovalRecord
                for apr_row in (
                    session.query(ApprovalRecord)
                    .filter(ApprovalRecord.org_id == source_org_id)
                    .all()
                ):
                    apr_row.org_id = target_org_id
                    apr_row.user_email = clean_email
                    if apr_row.requested_by == legacy_sub:
                        apr_row.requested_by = clean_email

                # 5. PendingResourceRecord
                for pend_row in (
                    session.query(PendingResourceRecord)
                    .filter(PendingResourceRecord.org_id == source_org_id)
                    .all()
                ):
                    pend_row.org_id = target_org_id
                    pend_row.user_email = clean_email

                # 6. PipelineRecord
                for pip_row in (
                    session.query(PipelineRecord)
                    .filter(PipelineRecord.org_id == source_org_id)
                    .all()
                ):
                    pip_row.org_id = target_org_id
                    pip_row.user_email = clean_email
                    if pip_row.triggered_by == legacy_sub:
                        pip_row.triggered_by = clean_email

                # 7. GuardrailRuleRecord (dedupe by (target_org_id, id))
                target_rule_ids = {
                    r[0]
                    for r in session.query(GuardrailRuleRecord.id)
                    .filter(GuardrailRuleRecord.org_id == target_org_id)
                    .all()
                }
                for gr_row in (
                    session.query(GuardrailRuleRecord)
                    .filter(GuardrailRuleRecord.org_id == source_org_id)
                    .all()
                ):
                    if gr_row.id in target_rule_ids:
                        session.delete(gr_row)
                    else:
                        gr_row.org_id = target_org_id
                        gr_row.user_email = clean_email
                        target_rule_ids.add(gr_row.id)
                session.flush()

                # 8. connector_terminal_sessions (if present)
                if "connector_terminal_sessions" in table_names:
                    session.execute(
                        text(
                            "UPDATE connector_terminal_sessions "
                            "SET org_id = :target_oid, user_email = :clean WHERE org_id = :src_oid"
                        ),
                        {"target_oid": target_org_id, "clean": clean_email, "src_oid": source_org_id},
                    )

                # 9. Delete source org RBAC/invite/membership rows & source org
                session.query(OrgPolicyBindingRecord).filter(
                    OrgPolicyBindingRecord.org_id == source_org_id
                ).delete(synchronize_session=False)
                session.query(OrgAccessPolicyRecord).filter(
                    OrgAccessPolicyRecord.org_id == source_org_id
                ).delete(synchronize_session=False)
                src_group_ids = [
                    r[0]
                    for r in session.query(OrgGroupRecord.id)
                    .filter(OrgGroupRecord.org_id == source_org_id)
                    .all()
                ]
                if src_group_ids:
                    session.query(OrgGroupMemberRecord).filter(
                        OrgGroupMemberRecord.group_id.in_(src_group_ids)
                    ).delete(synchronize_session=False)
                session.query(OrgGroupRecord).filter(
                    OrgGroupRecord.org_id == source_org_id
                ).delete(synchronize_session=False)
                session.query(OrgInviteRecord).filter(
                    OrgInviteRecord.org_id == source_org_id
                ).delete(synchronize_session=False)
                session.query(OrgMembershipRecord).filter(
                    OrgMembershipRecord.org_id == source_org_id
                ).delete(synchronize_session=False)
                session.delete(legacy_personal)
                session.flush()

            # Shared-org & User-level deduplication / re-keying (always run)
            for mem in (
                session.query(OrgMembershipRecord)
                .filter(OrgMembershipRecord.user_email == legacy_sub)
                .all()
            ):
                changed = True
                affected_org_ids.add(mem.org_id)
                existing_mem = (
                    session.query(OrgMembershipRecord)
                    .filter(
                        OrgMembershipRecord.org_id == mem.org_id,
                        OrgMembershipRecord.user_email == clean_email,
                    )
                    .first()
                )
                if existing_mem is not None:
                    if mem.base_role == "owner" and existing_mem.base_role != "owner":
                        existing_mem.base_role = "owner"
                    session.delete(mem)
                else:
                    mem.user_email = clean_email
                session.flush()

            inv_by_updated = (
                session.query(OrgMembershipRecord)
                .filter(OrgMembershipRecord.invited_by == legacy_sub)
                .update({OrgMembershipRecord.invited_by: clean_email}, synchronize_session=False)
            )
            if inv_by_updated:
                changed = True

            for gm in (
                session.query(OrgGroupMemberRecord)
                .filter(OrgGroupMemberRecord.user_email == legacy_sub)
                .all()
            ):
                changed = True
                existing_gm = (
                    session.query(OrgGroupMemberRecord)
                    .filter(
                        OrgGroupMemberRecord.group_id == gm.group_id,
                        OrgGroupMemberRecord.user_email == clean_email,
                    )
                    .first()
                )
                if existing_gm is not None:
                    session.delete(gm)
                else:
                    gm.user_email = clean_email
                session.flush()

            for binding in (
                session.query(OrgPolicyBindingRecord)
                .filter(
                    OrgPolicyBindingRecord.subject_type == "user",
                    OrgPolicyBindingRecord.subject_id == legacy_sub,
                )
                .all()
            ):
                changed = True
                affected_org_ids.add(binding.org_id)
                existing_binding = (
                    session.query(OrgPolicyBindingRecord)
                    .filter(
                        OrgPolicyBindingRecord.org_id == binding.org_id,
                        OrgPolicyBindingRecord.policy_id == binding.policy_id,
                        OrgPolicyBindingRecord.subject_type == "user",
                        OrgPolicyBindingRecord.subject_id == clean_email,
                    )
                    .first()
                )
                if existing_binding is not None:
                    session.delete(binding)
                else:
                    binding.subject_id = clean_email
                session.flush()

            inv_email_updated = (
                session.query(OrgInviteRecord)
                .filter(OrgInviteRecord.email == legacy_sub)
                .update({OrgInviteRecord.email: clean_email}, synchronize_session=False)
            )
            inv_inviter_updated = (
                session.query(OrgInviteRecord)
                .filter(OrgInviteRecord.invited_by == legacy_sub)
                .update({OrgInviteRecord.invited_by: clean_email}, synchronize_session=False)
            )
            org_creator_updated = (
                session.query(OrganizationRecord)
                .filter(OrganizationRecord.created_by == legacy_sub)
                .update({OrganizationRecord.created_by: clean_email}, synchronize_session=False)
            )
            if inv_email_updated or inv_inviter_updated or org_creator_updated:
                changed = True

            legacy_user = session.get(UserRecord, legacy_sub)
            if legacy_user is not None:
                changed = True
                email_user = session.get(UserRecord, clean_email)
                if email_user is not None:
                    if not (email_user.first_name or "").strip() and (legacy_user.first_name or "").strip():
                        email_user.first_name = legacy_user.first_name
                    if not (email_user.last_name or "").strip() and (legacy_user.last_name or "").strip():
                        email_user.last_name = legacy_user.last_name
                    if not (email_user.avatar_url or "").strip() and (legacy_user.avatar_url or "").strip():
                        email_user.avatar_url = legacy_user.avatar_url
                    if not (email_user.mobile_number or "").strip() and (legacy_user.mobile_number or "").strip():
                        email_user.mobile_number = legacy_user.mobile_number
                        if (legacy_user.mobile_country_code or "").strip():
                            email_user.mobile_country_code = legacy_user.mobile_country_code
                    session.delete(legacy_user)
                else:
                    migrated_user = UserRecord(
                        email=clean_email,
                        password_hash=legacy_user.password_hash,
                        first_name=legacy_user.first_name,
                        last_name=legacy_user.last_name,
                        account_type=legacy_user.account_type,
                        organization=legacy_user.organization,
                        auth_provider=legacy_user.auth_provider,
                        mobile_country_code=legacy_user.mobile_country_code,
                        mobile_number=legacy_user.mobile_number,
                        avatar_url=legacy_user.avatar_url,
                        created_at=legacy_user.created_at,
                    )
                    session.add(migrated_user)
                    session.flush()
                    session.delete(legacy_user)
                session.flush()

            for tbl in _TENANT_TABLES:
                if tbl not in table_names:
                    continue
                res = session.execute(
                    text(f'UPDATE "{tbl}" SET user_email = :clean WHERE user_email = :legacy'),
                    {"clean": clean_email, "legacy": legacy_sub},
                )
                if res.rowcount:
                    changed = True

            if "approvals" in table_names:
                res = session.execute(
                    text("UPDATE approvals SET requested_by = :clean WHERE requested_by = :legacy"),
                    {"clean": clean_email, "legacy": legacy_sub},
                )
                if res.rowcount:
                    changed = True

            if "pipelines" in table_names:
                res = session.execute(
                    text("UPDATE pipelines SET triggered_by = :clean WHERE triggered_by = :legacy"),
                    {"clean": clean_email, "legacy": legacy_sub},
                )
                if res.rowcount:
                    changed = True

        # Post-commit cleanup and memoization (only after session_scope exited cleanly)
        if source_org_to_invalidate:
            db_mgr.invalidate_org_dek_cache(source_org_to_invalidate)

        with _RECONCILED_SUB_LOCK:
            if len(_RECONCILED_SUB_IDENTITIES) >= _RECONCILED_CACHE_MAX_ENTRIES:
                _RECONCILED_SUB_IDENTITIES.clear()
            _RECONCILED_SUB_IDENTITIES.add(reconcile_key)

        if changed:
            eng = getattr(db_mgr, "engine", None)
            if eng is not None:
                eng_id = id(eng)
                connections._invalidate_account_conn_cache(eng_id, user_email=legacy_sub)
                connections._invalidate_account_conn_cache(eng_id, user_email=clean_email)
                for oid in affected_org_ids:
                    connections._invalidate_account_conn_cache(eng_id, org_id=oid)
            resources_service.invalidate_resource_cache(user_email=legacy_sub)
            resources_service.invalidate_resource_cache(user_email=clean_email)
            for oid in affected_org_ids:
                resources_service.invalidate_resource_cache(org_id=oid)

        return changed


@dataclass(frozen=True)
class TenantContext:
    user_email: str
    org_id: str
    org_slug: str
    org_name: str
    account_type: str  # "personal" | "organization"
    base_role: str     # "owner" | "admin" | "operator" | "viewer" | "custom"
    is_personal: bool


def default_guardrail_rules_payload() -> List[Dict[str, Any]]:
    now = datetime.now(timezone.utc).replace(tzinfo=None).isoformat() + "Z"
    return [
        {
            "id": "gr-cost-ceiling",
            "name": "Monthly FinOps Spend Ceiling",
            "description": "Cloud resources estimated above threshold require approval before calling AWS creation APIs.",
            "category": "FinOps",
            "severity": "approval",
            "enabled": True,
            "threshold": 250,
            "violations": 0,
            "updatedAt": now,
        },
        {
            "id": "gr-encryption",
            "name": "Enforce KMS / SSE Encryption at Rest",
            "description": "Blocks creating unencrypted S3, SQS, RDS, or ElastiCache resources and flags unencrypted AWS resources in live scans.",
            "category": "Security",
            "severity": "block",
            "enabled": True,
            "threshold": None,
            "violations": 0,
            "updatedAt": now,
        },
        {
            "id": "gr-public-access",
            "name": "Block Public Access & Privileged Pods",
            "description": "Blocks public RDS/S3 provisioning and blocks `privileged: true` pods during real pipeline manifest scans.",
            "category": "Network",
            "severity": "block",
            "enabled": True,
            "threshold": None,
            "violations": 0,
            "updatedAt": now,
        },
        {
            "id": "gr-prod-delete-lock",
            "name": "Production Resource Deletion Lock",
            "description": "Prevents deleting production cloud resources until unlocked.",
            "category": "Governance",
            "severity": "block",
            "enabled": True,
            "threshold": None,
            "violations": 0,
            "updatedAt": now,
        },
        {
            "id": "gr-region-allowlist",
            "name": "Approved Sovereignty Regions",
            "description": "Flags or blocks deployments outside approved regions (us-east-1, us-west-2, eu-west-1).",
            "category": "Compliance",
            "severity": "warn",
            "enabled": True,
            "threshold": None,
            "violations": 0,
            "updatedAt": now,
        },
    ]


def seed_default_guardrails(
    session: Session,
    org_id: str,
    user_email: str = "",
) -> List[GuardrailRuleRecord]:
    existing = (
        session.query(GuardrailRuleRecord)
        .filter(GuardrailRuleRecord.org_id == org_id)
        .order_by(GuardrailRuleRecord.sort_order.asc(), GuardrailRuleRecord.id.asc())
        .all()
    )
    if existing:
        return existing
    clean_email = normalize_email(user_email) if user_email else ""
    created: List[GuardrailRuleRecord] = []
    for idx, rule in enumerate(default_guardrail_rules_payload()):
        rec = GuardrailRuleRecord(
            org_id=org_id,
            id=rule["id"],
            user_email=clean_email,
            name=rule["name"],
            description=rule["description"],
            category=rule["category"],
            severity=rule["severity"],
            enabled=bool(rule["enabled"]),
            threshold=rule.get("threshold"),
            violations=int(rule.get("violations", 0)),
            updated_at=rule["updatedAt"],
            sort_order=idx,
        )
        session.add(rec)
        created.append(rec)
    session.flush()
    return created


def serialize_org(
    org: OrganizationRecord,
    membership: OrgMembershipRecord,
    effective: Optional[Any] = None,
) -> Dict[str, Any]:
    out: Dict[str, Any] = {
        "id": org.id,
        "slug": org.slug,
        "name": org.name,
        "accountType": org.account_type,
        "baseRole": membership.base_role,
        "isPersonal": org.account_type == "personal",
        "createdBy": org.created_by,
        "createdAt": org.created_at.isoformat() if org.created_at else None,
        "joinedAt": membership.joined_at.isoformat() if membership.joined_at else None,
    }
    if effective is not None:
        out["policyFingerprint"] = effective.policy_fingerprint
        out["platformScopes"] = list(effective.platform_scopes)
        out["isClusterAdmin"] = bool(effective.is_cluster_admin)
    return out


async def resolve_caller_email(request: Request, allow_default_email: bool = False) -> str:
    claims = await auth.require_auth_if_configured(request)
    auth_header = request.headers.get("authorization", "")
    token = auth_header.split(" ", 1)[1].strip() if auth_header.lower().startswith("bearer ") else ""

    if isinstance(claims, dict) and claims:
        if token.startswith("tesserak."):
            claim_email = (claims.get("email") or claims.get("sub") or "").strip()
            if not claim_email:
                raise HTTPException(status_code=401, detail="Authenticated session missing email claim.")
            return normalize_email(claim_email)
        claim_email = (claims.get("email") or "").strip()
        sub = (claims.get("sub") or "").strip()
        if claim_email:
            clean_email = normalize_email(claim_email)
            if sub and "|" in sub:
                try:
                    db_mgr = get_db()
                    await asyncio.to_thread(reconcile_legacy_sub_identity, db_mgr, sub, clean_email)
                except (RuntimeError, SQLAlchemyError) as exc:
                    logger.warning(
                        "Skipping legacy sub reconciliation for %s: %s",
                        clean_email,
                        exc,
                    )
            return clean_email
        if sub:
            return normalize_email(sub)
        raise HTTPException(status_code=401, detail="Authenticated token missing email and subject claims.")

    if auth.is_dev_header_auth_enabled():
        header_email = (request.headers.get("x-user-email") or "").strip()
        if header_email:
            return normalize_email(header_email)
        if allow_default_email:
            return normalize_email("demo@tesserak.dev")
    raise HTTPException(status_code=401, detail="Authentication required.")


async def resolve_tenant_context(
    request: Request,
    db: Optional[DatabaseManager] = None,
    allow_default_email: bool = False,
) -> TenantContext:
    user_email = await resolve_caller_email(request, allow_default_email=allow_default_email)
    db_mgr = db or get_db()
    requested_org_id = (request.headers.get("x-org-id") or "").strip()

    def _resolve_sync() -> TenantContext:
        with db_mgr.session_scope() as session:
            if requested_org_id:
                row = (
                    session.query(OrgMembershipRecord, OrganizationRecord)
                    .join(OrganizationRecord, OrgMembershipRecord.org_id == OrganizationRecord.id)
                    .filter(
                        OrgMembershipRecord.org_id == requested_org_id,
                        OrgMembershipRecord.user_email == user_email,
                    )
                    .first()
                )
                if not row:
                    raise HTTPException(
                        status_code=403,
                        detail="Not a member of the requested organization.",
                    )
                mem, org = row
            else:
                ensure_user_workspace(user_email, db=db_mgr, session=session)
                rows = (
                    session.query(OrgMembershipRecord, OrganizationRecord)
                    .join(OrganizationRecord, OrgMembershipRecord.org_id == OrganizationRecord.id)
                    .filter(OrgMembershipRecord.user_email == user_email)
                    .order_by(OrgMembershipRecord.joined_at.asc(), OrganizationRecord.created_at.asc())
                    .all()
                )
                if not rows:
                    raise HTTPException(status_code=403, detail="No organization membership found.")
                mem, org = next(
                    ((m, o) for m, o in rows if o.account_type == "personal"),
                    next(((m, o) for m, o in rows if m.base_role == "owner"), rows[0]),
                )
            return TenantContext(
                user_email=user_email,
                org_id=org.id,
                org_slug=org.slug,
                org_name=org.name,
                account_type=org.account_type,
                base_role=mem.base_role,
                is_personal=(org.account_type == "personal"),
            )

    return await asyncio.to_thread(_resolve_sync)


class OrgCreateRequest(BaseModel):
    name: str = Field(..., min_length=1, max_length=255)
    slug: Optional[str] = Field(default=None, max_length=128)
    accountType: Literal["personal", "organization"] = "organization"


class OrgPatchRequest(BaseModel):
    name: Optional[str] = Field(default=None, max_length=255)
    slug: Optional[str] = Field(default=None, max_length=128)


@router.get("/api/orgs")
async def list_orgs(request: Request) -> Dict[str, Any]:
    user_email = await resolve_caller_email(request, allow_default_email=False)
    requested_org_id = (request.headers.get("x-org-id") or "").strip()
    db_mgr = get_db()

    def _list_sync() -> Dict[str, Any]:
        from rbac_policy import resolve_effective_permissions

        with db_mgr.session_scope() as session:
            ensure_user_workspace(user_email, db=db_mgr, session=session)
            rows = (
                session.query(OrgMembershipRecord, OrganizationRecord)
                .join(OrganizationRecord, OrgMembershipRecord.org_id == OrganizationRecord.id)
                .filter(OrgMembershipRecord.user_email == user_email)
                .order_by(OrgMembershipRecord.joined_at.asc(), OrganizationRecord.created_at.asc())
                .all()
            )
            # Personal workspace first, then joined/created orgs
            rows_sorted = sorted(
                rows,
                key=lambda pair: (0 if pair[1].account_type == "personal" else 1, pair[0].joined_at or datetime.min),
            )
            orgs = [
                serialize_org(
                    org,
                    mem,
                    effective=resolve_effective_permissions(org.id, user_email, db=db_mgr, session=session),
                )
                for mem, org in rows_sorted
            ]
            org_ids = {o["id"] for o in orgs}
            if requested_org_id and requested_org_id in org_ids:
                active_org_id = requested_org_id
            else:
                active_org_id = orgs[0]["id"] if orgs else ""
            return {"orgs": orgs, "activeOrgId": active_org_id}

    return await asyncio.to_thread(_list_sync)


@router.post("/api/orgs", status_code=201)
async def create_org(payload: OrgCreateRequest, request: Request) -> Dict[str, Any]:
    user_email = await resolve_caller_email(request, allow_default_email=False)
    clean_name = (payload.name or "").strip()
    if not clean_name:
        raise HTTPException(status_code=422, detail="Organization name cannot be empty.")

    db_mgr = get_db()

    def _create_sync() -> Dict[str, Any]:
        import uuid

        with db_mgr.session_scope() as session:
            if payload.slug is not None and payload.slug.strip():
                candidate_slug = _slugify_org_label(payload.slug)
                if not _SLUG_CLEAN_RE.match(candidate_slug):
                    raise HTTPException(status_code=422, detail="Invalid organization slug.")
                conflict = (
                    session.query(OrganizationRecord.id)
                    .filter(OrganizationRecord.slug == candidate_slug)
                    .first()
                )
                if conflict is not None:
                    raise HTTPException(status_code=409, detail="Organization slug already exists.")
                final_slug = candidate_slug
            else:
                final_slug = _generate_unique_org_slug(session, clean_name)

            org = OrganizationRecord(
                id=str(uuid.uuid4()),
                slug=final_slug,
                name=clean_name,
                account_type=payload.accountType,
                dek_enc=db_mgr.generate_wrapped_dek(),
                created_by=user_email,
            )
            session.add(org)
            session.flush()
            mem = OrgMembershipRecord(
                org_id=org.id,
                user_email=user_email,
                base_role="owner",
                invited_by=user_email,
            )
            session.add(mem)
            session.flush()
            seed_default_guardrails(session, org.id, user_email=user_email)
            return serialize_org(org, mem)

    return await asyncio.to_thread(_create_sync)


@router.patch("/api/orgs/{org_id}")
async def update_org(org_id: str, payload: OrgPatchRequest, request: Request) -> Dict[str, Any]:
    user_email = await resolve_caller_email(request, allow_default_email=False)
    db_mgr = get_db()

    def _patch_sync() -> Dict[str, Any]:
        with db_mgr.session_scope() as session:
            row = (
                session.query(OrgMembershipRecord, OrganizationRecord)
                .join(OrganizationRecord, OrgMembershipRecord.org_id == OrganizationRecord.id)
                .filter(
                    OrgMembershipRecord.org_id == org_id,
                    OrgMembershipRecord.user_email == user_email,
                )
                .first()
            )
            if not row:
                raise HTTPException(status_code=403, detail="Not a member of this organization.")
            mem, org = row
            if mem.base_role not in ("owner", "admin"):
                raise HTTPException(status_code=403, detail="Only owners and admins can update an organization.")

            if payload.name is not None:
                clean_name = payload.name.strip()
                if not clean_name:
                    raise HTTPException(status_code=422, detail="Organization name cannot be empty.")
                org.name = clean_name

            if payload.slug is not None:
                clean_slug = _slugify_org_label(payload.slug)
                if not clean_slug or not _SLUG_CLEAN_RE.match(clean_slug):
                    raise HTTPException(status_code=422, detail="Invalid organization slug.")
                conflict = (
                    session.query(OrganizationRecord.id)
                    .filter(
                        OrganizationRecord.slug == clean_slug,
                        OrganizationRecord.id != org.id,
                    )
                    .first()
                )
                if conflict is not None:
                    raise HTTPException(status_code=409, detail="Organization slug already exists.")
                org.slug = clean_slug

            org.updated_at = datetime.now(timezone.utc).replace(tzinfo=None)
            session.flush()
            return serialize_org(org, mem)

    return await asyncio.to_thread(_patch_sync)


@router.delete("/api/orgs/{org_id}")
async def delete_org(org_id: str, request: Request) -> Dict[str, Any]:
    user_email = await resolve_caller_email(request, allow_default_email=False)
    db_mgr = get_db()

    def _delete_sync() -> Dict[str, Any]:
        with db_mgr.session_scope() as session:
            mem = (
                session.query(OrgMembershipRecord)
                .filter(
                    OrgMembershipRecord.org_id == org_id,
                    OrgMembershipRecord.user_email == user_email,
                )
                .first()
            )
            if not mem or mem.base_role != "owner":
                raise HTTPException(status_code=403, detail="Only an organization owner can delete this workspace.")

            total_memberships = (
                session.query(OrgMembershipRecord)
                .filter(OrgMembershipRecord.user_email == user_email)
                .count()
            )
            if total_memberships <= 1:
                raise HTTPException(status_code=400, detail="Cannot delete your sole remaining workspace.")

            org = session.get(OrganizationRecord, org_id)
            if not org:
                raise HTTPException(status_code=404, detail="Organization not found.")

            # Delete all org-scoped rows atomically across all tenant tables
            for model in (
                AwsConnectionRecord,
                ClusterStateRecord,
                IntegrationRecord,
                GuardrailRuleRecord,
                ApprovalRecord,
                PendingResourceRecord,
                PipelineRecord,
            ):
                session.query(model).filter(model.org_id == org_id).delete(synchronize_session=False)

            insp = inspect(db_mgr.engine)
            table_names = set(insp.get_table_names())
            if "connector_terminal_sessions" in table_names:
                session.execute(
                    text("DELETE FROM connector_terminal_sessions WHERE org_id = :oid"),
                    {"oid": org_id},
                )

            # Explicitly delete RBAC/invite tables (important for SQLite where FK cascades may be disabled)
            session.query(OrgPolicyBindingRecord).filter(OrgPolicyBindingRecord.org_id == org_id).delete(
                synchronize_session=False
            )
            session.query(OrgAccessPolicyRecord).filter(OrgAccessPolicyRecord.org_id == org_id).delete(
                synchronize_session=False
            )
            group_ids = [
                r[0]
                for r in session.query(OrgGroupRecord.id)
                .filter(OrgGroupRecord.org_id == org_id)
                .all()
            ]
            if group_ids:
                session.query(OrgGroupMemberRecord).filter(
                    OrgGroupMemberRecord.group_id.in_(group_ids)
                ).delete(synchronize_session=False)
            session.query(OrgGroupRecord).filter(OrgGroupRecord.org_id == org_id).delete(
                synchronize_session=False
            )
            session.query(OrgInviteRecord).filter(OrgInviteRecord.org_id == org_id).delete(
                synchronize_session=False
            )

            session.query(OrgMembershipRecord).filter(OrgMembershipRecord.org_id == org_id).delete(
                synchronize_session=False
            )
            session.delete(org)
            session.flush()

        db_mgr.invalidate_org_dek_cache(org_id)
        resources_service.invalidate_resource_cache(org_id=org_id)
        return {"status": "deleted", "orgId": org_id}

    return await asyncio.to_thread(_delete_sync)
