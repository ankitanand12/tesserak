from __future__ import annotations

import asyncio
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Dict, List, Literal, Optional
import re

from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel, Field
from sqlalchemy import inspect, text
from sqlalchemy.orm import Session

import auth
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
    _generate_unique_org_slug,
    _slugify_org_label,
    ensure_user_workspace,
    get_db,
    normalize_email,
)
import resources_service

router = APIRouter(tags=["Organizations"])

_SLUG_CLEAN_RE = re.compile(r"^[a-z0-9](?:[a-z0-9-]{0,126}[a-z0-9])?$")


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
        if claim_email:
            return normalize_email(claim_email)
        sub = (claims.get("sub") or "").strip()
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
