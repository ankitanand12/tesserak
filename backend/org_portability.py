from __future__ import annotations

import argparse
import asyncio
import base64
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import secrets
import sys
from typing import Any, Dict, List, Optional
import uuid

from cryptography.fernet import Fernet, InvalidToken
from fastapi import APIRouter, Body, HTTPException, Request
from pydantic import BaseModel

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
    OrgMembershipRecord,
    OrgPolicyBindingRecord,
    OrganizationRecord,
    PendingResourceRecord,
    PipelineRecord,
    _slugify_org_label,
    get_db,
    normalize_email,
)
from org_context import resolve_caller_email, serialize_org

router = APIRouter(tags=["Organization Portability"])

BUNDLE_SCHEMA_VERSION = "tesserak.org.bundle/v1"
PBKDF2_ITERATIONS = 600_000
REDACTED_SENTINEL = "[REDACTED]"


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).replace(tzinfo=None).isoformat() + "Z"


def _derive_bundle_fernet(passphrase: str, salt: bytes, iterations: int = PBKDF2_ITERATIONS) -> Fernet:
    dk = hashlib.pbkdf2_hmac(
        "sha256",
        passphrase.encode("utf-8"),
        salt,
        iterations,
        dklen=32,
    )
    return Fernet(base64.urlsafe_b64encode(dk))


def _encrypt_bundle_secret(fernet: Fernet, plaintext: str) -> str:
    token = fernet.encrypt(plaintext.encode("utf-8")).decode("ascii")
    return f"bundle:v1:{token}"


def _decrypt_bundle_secret(fernet: Fernet, value: Optional[str]) -> str:
    if not value:
        return ""
    if not isinstance(value, str) or not value.startswith("bundle:v1:"):
        raise ValueError("Invalid encrypted bundle secret format.")
    token = value[len("bundle:v1:") :]
    try:
        return fernet.decrypt(token.encode("ascii")).decode("utf-8")
    except InvalidToken as exc:
        raise ValueError("Invalid passphrase or corrupted bundle secret.") from exc


class OrgExportRequest(BaseModel):
    includeSecrets: bool = False
    passphrase: Optional[str] = None


def export_org_bundle(
    org_id: str,
    caller_email: str,
    *,
    include_secrets: bool = False,
    passphrase: Optional[str] = None,
    db: Optional[DatabaseManager] = None,
) -> Dict[str, Any]:
    clean_caller = normalize_email(caller_email)
    if include_secrets and len(passphrase or "") < 8:
        raise HTTPException(
            status_code=422,
            detail="Passphrase must be at least 8 characters when includeSecrets is true.",
        )

    bundle_fernet: Optional[Fernet] = None
    crypto_meta: Dict[str, Any] = {
        "kdf": None,
        "iterations": 0,
        "saltB64": None,
        "cipher": None,
    }
    if include_secrets:
        salt = os.urandom(16)
        bundle_fernet = _derive_bundle_fernet(passphrase or "", salt, PBKDF2_ITERATIONS)
        crypto_meta = {
            "kdf": "PBKDF2-HMAC-SHA256",
            "iterations": PBKDF2_ITERATIONS,
            "saltB64": base64.b64encode(salt).decode("ascii"),
            "cipher": "Fernet",
        }

    db_mgr = db or get_db()
    with db_mgr.session_scope() as session:
        mem = (
            session.query(OrgMembershipRecord)
            .filter(
                OrgMembershipRecord.org_id == org_id,
                OrgMembershipRecord.user_email == clean_caller,
            )
            .first()
        )
        if not mem or mem.base_role != "owner":
            raise HTTPException(
                status_code=403,
                detail="Only an organization owner can export this workspace.",
            )
        org = session.get(OrganizationRecord, org_id)
        if not org:
            raise HTTPException(status_code=404, detail="Organization not found.")

        members = (
            session.query(OrgMembershipRecord)
            .filter(OrgMembershipRecord.org_id == org_id)
            .order_by(OrgMembershipRecord.joined_at.asc())
            .all()
        )
        aws_rows = (
            session.query(AwsConnectionRecord)
            .filter(AwsConnectionRecord.org_id == org_id)
            .order_by(AwsConnectionRecord.created_at.asc())
            .all()
        )
        int_rows = (
            session.query(IntegrationRecord)
            .filter(IntegrationRecord.org_id == org_id)
            .order_by(IntegrationRecord.created_at.asc())
            .all()
        )
        gr_rows = (
            session.query(GuardrailRuleRecord)
            .filter(GuardrailRuleRecord.org_id == org_id)
            .order_by(GuardrailRuleRecord.sort_order.asc(), GuardrailRuleRecord.id.asc())
            .all()
        )
        cs_rows = (
            session.query(ClusterStateRecord)
            .filter(ClusterStateRecord.org_id == org_id)
            .order_by(ClusterStateRecord.id.asc())
            .all()
        )
        pip_rows = (
            session.query(PipelineRecord)
            .filter(PipelineRecord.org_id == org_id)
            .order_by(PipelineRecord.created_at.asc())
            .all()
        )
        apr_rows = (
            session.query(ApprovalRecord)
            .filter(ApprovalRecord.org_id == org_id)
            .order_by(ApprovalRecord.created_at.asc())
            .all()
        )
        pend_rows = (
            session.query(PendingResourceRecord)
            .filter(PendingResourceRecord.org_id == org_id)
            .order_by(PendingResourceRecord.created_at.asc())
            .all()
        )

        # Phase 3 RBAC groups, policies, and policy bindings
        groups_data: List[Dict[str, Any]] = []
        policies_data: List[Dict[str, Any]] = []
        bindings_data: List[Dict[str, Any]] = []
        grp_rows = (
            session.query(OrgGroupRecord)
            .filter(OrgGroupRecord.org_id == org_id)
            .order_by(OrgGroupRecord.created_at.asc(), OrgGroupRecord.id.asc())
            .all()
        )
        for g in grp_rows:
            gm_rows = (
                session.query(OrgGroupMemberRecord)
                .filter(OrgGroupMemberRecord.group_id == g.id)
                .order_by(OrgGroupMemberRecord.user_email.asc())
                .all()
            )
            groups_data.append(
                {
                    "id": g.id,
                    "name": g.name,
                    "description": g.description or "",
                    "members": [m.user_email for m in gm_rows],
                }
            )

        pol_rows = (
            session.query(OrgAccessPolicyRecord)
            .filter(OrgAccessPolicyRecord.org_id == org_id)
            .order_by(OrgAccessPolicyRecord.created_at.asc(), OrgAccessPolicyRecord.id.asc())
            .all()
        )
        for pol in pol_rows:
            policies_data.append(
                {
                    "id": pol.id,
                    "name": pol.name,
                    "description": pol.description or "",
                    "rules": list(pol.rules_json or []),
                }
            )

        bind_rows = (
            session.query(OrgPolicyBindingRecord)
            .filter(OrgPolicyBindingRecord.org_id == org_id)
            .order_by(OrgPolicyBindingRecord.created_at.asc(), OrgPolicyBindingRecord.id.asc())
            .all()
        )
        for b in bind_rows:
            bindings_data.append(
                {
                    "id": b.id,
                    "policyId": b.policy_id,
                    "subjectType": b.subject_type,
                    "subjectId": b.subject_id,
                }
            )

        aws_export: List[Dict[str, Any]] = []
        for c in aws_rows:
            auth_method = getattr(c, "auth_method", None) or "access_key"
            if include_secrets and bundle_fernet is not None:
                plain_secret = db_mgr.decrypt_org_str(org_id, c.secret_key_enc)
                secret_out = _encrypt_bundle_secret(bundle_fernet, plain_secret) if plain_secret else ""
            elif auth_method == "access_key" or c.secret_key_enc:
                secret_out = REDACTED_SENTINEL
            else:
                secret_out = ""

            raw_external_id_enc = getattr(c, "external_id_enc", None)
            if raw_external_id_enc:
                if include_secrets and bundle_fernet is not None:
                    plain_ext = db_mgr.decrypt_org_str(org_id, raw_external_id_enc)
                    ext_out: Optional[str] = (
                        _encrypt_bundle_secret(bundle_fernet, plain_ext) if plain_ext else ""
                    )
                else:
                    ext_out = REDACTED_SENTINEL
            else:
                ext_out = None

            aws_export.append(
                {
                    "id": c.id,
                    "userEmail": c.user_email,
                    "accountName": c.account_name,
                    "authMethod": auth_method,
                    "accessKey": c.access_key,
                    "secretKey": secret_out,
                    "roleArn": getattr(c, "role_arn", None),
                    "externalId": ext_out,
                    "accountId": getattr(c, "account_id", None),
                    "clusterRoleArn": getattr(c, "cluster_role_arn", None),
                    "nodeRoleArn": getattr(c, "node_role_arn", None),
                    "permissionTier": getattr(c, "permission_tier", None),
                    "region": c.region,
                    "type": c.type,
                    "status": c.status,
                    "createdAt": c.created_at,
                    "lastUpdated": c.last_updated,
                }
            )

        int_export: List[Dict[str, Any]] = []
        for it in int_rows:
            if include_secrets and bundle_fernet is not None:
                plain_payload = db_mgr.decrypt_org_str(org_id, it.secret_payload_enc)
                secret_out = _encrypt_bundle_secret(bundle_fernet, plain_payload) if plain_payload else ""
            else:
                secret_out = REDACTED_SENTINEL
            int_export.append(
                {
                    "id": it.id,
                    "userEmail": it.user_email,
                    "name": it.name,
                    "provider": it.provider,
                    "category": it.category,
                    "scope": it.scope or "",
                    "endpoint": it.endpoint,
                    "credentialHint": it.credential_hint or "",
                    "status": it.status,
                    "lastCheckedAt": it.last_checked_at,
                    "latencyMs": int(it.latency_ms or 0),
                    "managedBy": it.managed_by,
                    "metadata": dict(it.metadata_json or {}),
                    "secretPayload": secret_out,
                }
            )

        return {
            "schemaVersion": BUNDLE_SCHEMA_VERSION,
            "exportedAt": _utc_now_iso(),
            "exportedBy": clean_caller,
            "includeSecrets": bool(include_secrets),
            "organization": {
                "id": org.id,
                "slug": org.slug,
                "name": org.name,
                "accountType": org.account_type,
                "createdBy": org.created_by,
            },
            "crypto": crypto_meta,
            "data": {
                "members": [
                    {
                        "userEmail": m.user_email,
                        "baseRole": m.base_role,
                        "invitedBy": m.invited_by,
                        "joinedAt": m.joined_at.isoformat() if m.joined_at else None,
                    }
                    for m in members
                ],
                "groups": groups_data,
                "policies": policies_data,
                "policyBindings": bindings_data,
                "awsConnections": aws_export,
                "integrations": int_export,
                "guardrailRules": [
                    {
                        "id": r.id,
                        "userEmail": r.user_email,
                        "name": r.name,
                        "description": r.description,
                        "category": r.category,
                        "severity": r.severity,
                        "enabled": bool(r.enabled),
                        "threshold": r.threshold,
                        "violations": int(r.violations or 0),
                        "updatedAt": r.updated_at,
                        "sortOrder": int(r.sort_order or 0),
                    }
                    for r in gr_rows
                ],
                "clusterStates": [
                    {
                        "userEmail": cs.user_email,
                        "clusterName": cs.cluster_name,
                        "lastUpdated": cs.last_updated,
                        "state": dict(cs.state_json or {}),
                    }
                    for cs in cs_rows
                ],
                "pipelines": [
                    {
                        "id": p.id,
                        "userEmail": p.user_email,
                        "name": p.name,
                        "repositoryUrl": p.repository_url,
                        "branch": p.branch,
                        "targetCluster": p.target_cluster,
                        "namespace": p.namespace,
                        "manifestPath": p.manifest_path,
                        "dockerfilePath": p.dockerfile_path or "",
                        "imageTag": p.image_tag or "",
                        "gitIntegrationId": p.git_integration_id,
                        "verifiedRemoteSha": p.verified_remote_sha,
                        "lastRunNumber": int(p.last_run_number or 0),
                        "status": p.status,
                        "durationSec": float(p.duration_sec or 0.0),
                        "triggeredBy": p.triggered_by,
                        "lastRunAt": p.last_run_at,
                        "stages": list(p.stages_json or []),
                        "recentRuns": list(p.recent_runs_json or []),
                    }
                    for p in pip_rows
                ],
                "approvals": [
                    {
                        "id": a.id,
                        "userEmail": a.user_email,
                        "resourceId": a.resource_id,
                        "resourceName": a.resource_name,
                        "resourceKind": a.resource_kind,
                        "environment": a.environment,
                        "requestedBy": a.requested_by,
                        "estimatedMonthlyCost": float(a.estimated_monthly_cost or 0.0),
                        "triggeredRule": a.triggered_rule,
                        "reason": a.reason,
                        "status": a.status,
                        "createdAt": a.created_at,
                        "decidedAt": a.decided_at,
                        "comment": a.comment,
                        "provisionSpec": a.provision_spec_json,
                    }
                    for a in apr_rows
                ],
                "pendingResources": [
                    {
                        "id": pr.id,
                        "userEmail": pr.user_email,
                        "payload": dict(pr.payload_json or {}),
                        "createdAt": pr.created_at,
                    }
                    for pr in pend_rows
                ],
            },
        }


def import_org_bundle(
    bundle: Dict[str, Any],
    *,
    passphrase: Optional[str] = None,
    owner_email: Optional[str] = None,
    target_name: Optional[str] = None,
    target_slug: Optional[str] = None,
    db: Optional[DatabaseManager] = None,
) -> Dict[str, Any]:
    if not isinstance(bundle, dict) or bundle.get("schemaVersion") != BUNDLE_SCHEMA_VERSION:
        raise HTTPException(
            status_code=422,
            detail=f"Invalid or unsupported bundle schemaVersion (expected '{BUNDLE_SCHEMA_VERSION}').",
        )

    data = bundle.get("data")
    if not isinstance(data, dict):
        raise HTTPException(status_code=422, detail="Bundle is missing 'data' payload.")

    org_meta = bundle.get("organization") or {}
    include_secrets = bool(bundle.get("includeSecrets"))
    resolved_owner = normalize_email(
        owner_email or bundle.get("exportedBy") or org_meta.get("createdBy")
    )

    from connections import (
        VALID_AUTH_METHODS,
        build_synthetic_access_key,
        is_host_role_enabled,
        ConnectionManager,
        extract_account_id_from_role_arn,
    )

    aws_items = list(data.get("awsConnections") or [])
    int_items = list(data.get("integrations") or [])
    for item in aws_items:
        raw_method = (item.get("authMethod") or "access_key").strip()
        if raw_method not in VALID_AUTH_METHODS:
            raise HTTPException(
                status_code=422,
                detail=f"Unsupported AWS authMethod in bundle: {raw_method}",
            )

    # 1. Verify passphrase and decrypt ALL secrets BEFORE touching DB
    decrypted_aws_secrets: List[Optional[str]] = []
    decrypted_aws_external_ids: List[Optional[str]] = []
    decrypted_int_secrets: List[Optional[str]] = []
    if include_secrets:
        if not passphrase:
            raise HTTPException(
                status_code=422,
                detail="Passphrase is required to import a bundle that includes secrets.",
            )
        crypto_meta = bundle.get("crypto") or {}
        salt_b64 = crypto_meta.get("saltB64") or ""
        raw_iterations = crypto_meta.get("iterations")
        try:
            requested_iterations = (
                PBKDF2_ITERATIONS if raw_iterations in (None, 0) else int(raw_iterations)
            )
        except (TypeError, ValueError, OverflowError) as exc:
            raise HTTPException(
                status_code=422,
                detail="Bundle crypto.iterations is not a valid integer.",
            ) from exc
        # The bundle crypto header is untrusted metadata. The platform fixes the KDF
        # cost (export always writes PBKDF2_ITERATIONS, and the bundle format is
        # documented as 600,000 iterations), so a caller-supplied cost is never
        # honoured and an oversized value can never buy attacker-chosen server CPU.
        if requested_iterations != PBKDF2_ITERATIONS:
            raise HTTPException(
                status_code=422,
                detail=(
                    "Unsupported bundle KDF cost: expected exactly "
                    f"{PBKDF2_ITERATIONS} iterations."
                ),
            )
        try:
            salt = base64.b64decode(salt_b64)
            if len(salt) < 8:
                raise ValueError("Invalid salt")
            bundle_fernet = _derive_bundle_fernet(passphrase, salt, PBKDF2_ITERATIONS)
        except Exception as exc:
            raise HTTPException(status_code=400, detail=f"Invalid bundle crypto header: {exc}") from exc

        try:
            for item in aws_items:
                raw_sec = item.get("secretKey")
                if not raw_sec or raw_sec == REDACTED_SENTINEL:
                    decrypted_aws_secrets.append(None)
                else:
                    decrypted_aws_secrets.append(_decrypt_bundle_secret(bundle_fernet, raw_sec))

                raw_ext = item.get("externalId")
                if not raw_ext:
                    decrypted_aws_external_ids.append(None)
                elif raw_ext == REDACTED_SENTINEL:
                    decrypted_aws_external_ids.append(REDACTED_SENTINEL)
                else:
                    decrypted_aws_external_ids.append(_decrypt_bundle_secret(bundle_fernet, raw_ext))

            for item in int_items:
                raw_sec = item.get("secretPayload")
                if not raw_sec or raw_sec == REDACTED_SENTINEL:
                    decrypted_int_secrets.append(None)
                else:
                    decrypted_int_secrets.append(_decrypt_bundle_secret(bundle_fernet, raw_sec))
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
    else:
        decrypted_aws_secrets = [None] * len(aws_items)
        decrypted_aws_external_ids = [
            REDACTED_SENTINEL
            if item.get("externalId") == REDACTED_SENTINEL
            or (isinstance(item.get("externalId"), str) and item["externalId"].startswith("bundle:v1:"))
            else None
            for item in aws_items
        ]
        decrypted_int_secrets = [None] * len(int_items)

    db_mgr = db or get_db()
    final_name = (target_name or org_meta.get("name") or "Imported Workspace").strip() or "Imported Workspace"
    acct_type = org_meta.get("accountType")
    if acct_type not in ("personal", "organization"):
        acct_type = "organization"

    # Generate fresh DEK for the imported org and wrap with target platform master key
    raw_dek = Fernet.generate_key().decode("ascii")
    dek_enc = db_mgr.encrypt_str(raw_dek)
    org_fernet = Fernet(raw_dek.encode("ascii"))

    def _enc_new_org(plaintext: str) -> str:
        tok = org_fernet.encrypt(plaintext.encode("utf-8")).decode("ascii")
        return f"enc:v2:{tok}"

    # Enforce the global one-connector-per-AWS-account rule on import, BEFORE the import
    # transaction opens (reusing _find_account_conflict_sync so the rule matches the
    # create/update path exactly). import_org_bundle runs in a worker thread via
    # asyncio.to_thread at the endpoint, so ConnectionManager._create_lock does not apply
    # here and there is no DB unique index; a concurrent create racing this import is a
    # documented best-effort residual (imports are rare admin actions). Conflicting
    # connectors are skipped and reported, not fatal.
    #
    # The resolved account is computed once per item and reused for both the conflict check
    # and the stored account_id column, so a connector whose account comes only from roleArn
    # is persisted (and stays visible to future uniqueness checks) rather than stored NULL.
    mgr = ConnectionManager("connections", db=db_mgr)
    seen_in_bundle: set[tuple[str, str]] = set()
    resolved_accounts: List[Optional[str]] = [None] * len(aws_items)
    skip_reasons: List[Optional[str]] = [None] * len(aws_items)
    skipped: List[Dict[str, Optional[str]]] = []
    for idx, item in enumerate(aws_items):
        conn_type = (item.get("type") or "aws").strip()
        role_arn = (item.get("roleArn") or "").strip() or None
        resolved = (item.get("accountId") or "").strip() or extract_account_id_from_role_arn(role_arn)
        resolved_accounts[idx] = resolved
        if not resolved:
            # Allow unresolvable accounts (no accountId and no roleArn). Rejecting these
            # would break legacy bundles and test_multitenant_orgs, which imports a
            # connector with neither. Never add an empty resolved to seen_in_bundle.
            continue
        # Key by (type, account) to mirror the (account_id, type) scoping the DB check uses,
        # so intra-bundle dedup stays consistent with the cross-workspace check. Mark the
        # account as seen BEFORE the conflict check so it is conflict-checked exactly once:
        # a later item carrying the same account is a bundle duplicate regardless of whether
        # this first occurrence imported or was skipped (otherwise an already-connected
        # account listed twice would be reported as already_connected twice).
        if (conn_type, resolved) in seen_in_bundle:
            skip_reasons[idx] = "duplicate_in_bundle"
            skipped.append(
                {
                    "accountName": item.get("accountName") or "AWS Account",
                    "accountId": resolved,
                    "reason": "duplicate_in_bundle",
                }
            )
            continue
        seen_in_bundle.add((conn_type, resolved))
        # org_id=None → any row with this account conflicts ("taken anywhere"). No
        # self_access_key / exclude_connection_id, so the identical-credential short-circuit
        # never fires and the check is purely "is this account already connected?". The
        # report copies only the bundle item's own name/account — never the holding
        # workspace's org id/name or the conflicting connector id (non-leaking).
        conflict = mgr._find_account_conflict_sync(resolved, None, resolved_owner, connection_type=conn_type)
        if conflict is not None:
            skip_reasons[idx] = "already_connected"
            skipped.append(
                {
                    "accountName": item.get("accountName") or "AWS Account",
                    "accountId": resolved,
                    "reason": "already_connected",
                }
            )

    with db_mgr.session_scope() as session:
        if target_slug is not None and target_slug.strip():
            candidate_slug = _slugify_org_label(target_slug)
            exists = (
                session.query(OrganizationRecord.id)
                .filter(OrganizationRecord.slug == candidate_slug)
                .first()
            )
            if exists is not None:
                raise HTTPException(status_code=409, detail="Target organization slug already exists.")
            final_slug = candidate_slug
        else:
            base_slug = _slugify_org_label(org_meta.get("slug") or final_name)
            candidate = base_slug
            while (
                session.query(OrganizationRecord.id)
                .filter(OrganizationRecord.slug == candidate)
                .first()
                is not None
            ):
                candidate = f"{base_slug[:40].strip('-') or 'workspace'}-imported-{secrets.token_hex(2)}"
            final_slug = candidate

        new_org_id = str(uuid.uuid4())
        org = OrganizationRecord(
            id=new_org_id,
            slug=final_slug,
            name=final_name,
            account_type=acct_type,
            dek_enc=dek_enc,
            created_by=resolved_owner,
        )
        session.add(org)
        session.flush()

        # Memberships: ensure caller / --owner always receives owner membership
        owner_mem = OrgMembershipRecord(
            org_id=new_org_id,
            user_email=resolved_owner,
            base_role="owner",
            invited_by=resolved_owner,
        )
        session.add(owner_mem)
        seen_members = {resolved_owner}
        for m in data.get("members") or []:
            em = normalize_email(m.get("userEmail"))
            if not em or em in seen_members:
                continue
            seen_members.add(em)
            role = m.get("baseRole") if m.get("baseRole") in ("owner", "admin", "operator", "viewer", "custom") else "viewer"
            session.add(
                OrgMembershipRecord(
                    org_id=new_org_id,
                    user_email=em,
                    base_role=role,
                    invited_by=normalize_email(m.get("invitedBy")) if m.get("invitedBy") else resolved_owner,
                )
            )

        # AWS connections
        now_iso = _utc_now_iso()
        for idx, (item, plain_secret, plain_ext) in enumerate(
            zip(aws_items, decrypted_aws_secrets, decrypted_aws_external_ids)
        ):
            # Skip connectors that conflict with an already-connected account or duplicate an
            # earlier item in this same bundle (decided in the pre-validation pass above).
            if skip_reasons[idx]:
                continue
            auth_method = (item.get("authMethod") or "access_key").strip()
            role_arn = (item.get("roleArn") or "").strip() or None
            # Persist the resolved account (accountId or roleArn-derived) so the connector is
            # visible to future uniqueness checks instead of being stored with a NULL account.
            account_id = resolved_accounts[idx]
            cluster_role_arn = (item.get("clusterRoleArn") or "").strip() or None
            node_role_arn = (item.get("nodeRoleArn") or "").strip() or None
            permission_tier = (item.get("permissionTier") or "").strip() or None
            resolved_access_key = build_synthetic_access_key(
                auth_method,
                account_id=account_id,
                role_arn=role_arn,
                access_key=item.get("accessKey"),
            )

            ext_redacted = plain_ext == REDACTED_SENTINEL or item.get("externalId") == REDACTED_SENTINEL
            has_ext = plain_ext is not None and plain_ext != "" and not ext_redacted
            ext_enc = _enc_new_org(plain_ext) if has_ext else None

            if auth_method == "access_key":
                has_secret = plain_secret is not None and plain_secret != ""
                sec_enc = _enc_new_org(plain_secret) if has_secret else ""
                status = item.get("status", "connected") if has_secret else "needs_credentials"
            elif auth_method == "iam_role":
                sec_enc = ""
                status = (
                    item.get("status", "connected")
                    if (role_arn and not ext_redacted)
                    else "needs_credentials"
                )
            elif auth_method == "oidc_role":
                sec_enc = ""
                # Imported org gets a new org_id, so the OIDC sub claim
                # (org:<org_id>:aws:<account_id>) changes and trust must be re-verified.
                status = "needs_credentials"
            elif auth_method == "host_role":
                sec_enc = ""
                ext_enc = None
                status = item.get("status", "connected") if is_host_role_enabled() else "needs_credentials"
            else:
                sec_enc = ""
                status = "needs_credentials"

            conn_type = item.get("type") or "aws"
            new_conn_id = f"{conn_type}_{datetime.now(timezone.utc).strftime('%Y%m%d%H%M%S')}_{uuid.uuid4().hex[:6]}"
            session.add(
                AwsConnectionRecord(
                    id=new_conn_id,
                    org_id=new_org_id,
                    user_email=normalize_email(item.get("userEmail") or resolved_owner),
                    account_name=item.get("accountName") or "AWS Account",
                    access_key=resolved_access_key,
                    secret_key_enc=sec_enc,
                    region=item.get("region"),
                    type=conn_type,
                    auth_method=auth_method,
                    role_arn=role_arn,
                    external_id_enc=ext_enc,
                    account_id=account_id,
                    cluster_role_arn=cluster_role_arn,
                    node_role_arn=node_role_arn,
                    permission_tier=permission_tier,
                    status=status,
                    created_at=item.get("createdAt") or now_iso,
                    last_updated=item.get("lastUpdated") or now_iso,
                )
            )

        # Integrations + id_map
        int_id_map: Dict[str, str] = {}
        for item, plain_payload in zip(int_items, decrypted_int_secrets):
            old_id = str(item.get("id") or "")
            new_id = f"int-{uuid.uuid4().hex[:8]}"
            if old_id:
                int_id_map[old_id] = new_id
            if plain_payload is not None and plain_payload != "":
                sec_enc = _enc_new_org(plain_payload)
                status = item.get("status", "connected")
            elif not include_secrets or item.get("secretPayload") == REDACTED_SENTINEL:
                sec_enc = ""
                status = "needs_credentials"
            else:
                sec_enc = ""
                status = item.get("status", "connected")
            session.add(
                IntegrationRecord(
                    id=new_id,
                    org_id=new_org_id,
                    user_email=normalize_email(item.get("userEmail") or resolved_owner),
                    name=item.get("name") or "Integration",
                    provider=item.get("provider") or "github",
                    category=item.get("category") or "scm",
                    scope=item.get("scope") or "",
                    endpoint=item.get("endpoint"),
                    credential_hint=item.get("credentialHint") or "",
                    status=status,
                    last_checked_at=item.get("lastCheckedAt") or now_iso,
                    latency_ms=int(item.get("latencyMs") or 0),
                    managed_by=item.get("managedBy") or "tesserak",
                    metadata_json=dict(item.get("metadata") or {}),
                    secret_payload_enc=sec_enc,
                )
            )

        # Guardrail rules (keep rule id within new org)
        for idx, r in enumerate(data.get("guardrailRules") or []):
            session.add(
                GuardrailRuleRecord(
                    org_id=new_org_id,
                    id=str(r["id"]),
                    user_email=normalize_email(r.get("userEmail") or resolved_owner),
                    name=r.get("name") or "",
                    description=r.get("description") or "",
                    category=r.get("category") or "Security",
                    severity=r.get("severity") or "warn",
                    enabled=bool(r.get("enabled", True)),
                    threshold=r.get("threshold"),
                    violations=int(r.get("violations") or 0),
                    updated_at=r.get("updatedAt") or now_iso,
                    sort_order=int(r.get("sortOrder") if r.get("sortOrder") is not None else idx),
                )
            )

        # Cluster states
        for cs in data.get("clusterStates") or []:
            session.add(
                ClusterStateRecord(
                    org_id=new_org_id,
                    user_email=normalize_email(cs.get("userEmail") or resolved_owner),
                    cluster_name=cs["clusterName"],
                    last_updated=cs.get("lastUpdated") or now_iso,
                    state_json=dict(cs.get("state") or {}),
                )
            )

        # Pending resources + id_map
        pend_id_map: Dict[str, str] = {}
        for pr in data.get("pendingResources") or []:
            old_pend_id = str(pr.get("id") or "")
            new_pend_id = f"res-{uuid.uuid4().hex[:8]}"
            if old_pend_id:
                pend_id_map[old_pend_id] = new_pend_id
            payload_copy = dict(pr.get("payload") or {})
            payload_copy["id"] = new_pend_id
            session.add(
                PendingResourceRecord(
                    id=new_pend_id,
                    org_id=new_org_id,
                    user_email=normalize_email(pr.get("userEmail") or resolved_owner),
                    payload_json=payload_copy,
                    created_at=pr.get("createdAt") or now_iso,
                )
            )

        # Approvals (remapping resource_id via pend_id_map)
        for a in data.get("approvals") or []:
            old_res_id = str(a.get("resourceId") or "")
            session.add(
                ApprovalRecord(
                    id=f"apr-{uuid.uuid4().hex[:8]}",
                    org_id=new_org_id,
                    user_email=normalize_email(a.get("userEmail") or resolved_owner),
                    resource_id=pend_id_map.get(old_res_id, old_res_id),
                    resource_name=a.get("resourceName") or "",
                    resource_kind=a.get("resourceKind") or "",
                    environment=a.get("environment") or "staging",
                    requested_by=a.get("requestedBy") or resolved_owner,
                    estimated_monthly_cost=float(a.get("estimatedMonthlyCost") or 0.0),
                    triggered_rule=a.get("triggeredRule") or "",
                    reason=a.get("reason") or "",
                    status=a.get("status") or "pending",
                    created_at=a.get("createdAt") or now_iso,
                    decided_at=a.get("decidedAt"),
                    comment=a.get("comment"),
                    provision_spec_json=a.get("provisionSpec"),
                )
            )

        # Pipelines (remapping git_integration_id via int_id_map)
        for p in data.get("pipelines") or []:
            old_git_id = p.get("gitIntegrationId")
            mapped_git_id = int_id_map.get(old_git_id, old_git_id) if old_git_id else None
            session.add(
                PipelineRecord(
                    id=f"pip-{uuid.uuid4().hex[:8]}",
                    org_id=new_org_id,
                    user_email=normalize_email(p.get("userEmail") or resolved_owner),
                    name=p.get("name") or "Pipeline",
                    repository_url=p.get("repositoryUrl") or "",
                    branch=p.get("branch") or "main",
                    target_cluster=p.get("targetCluster") or "",
                    namespace=p.get("namespace") or "default",
                    manifest_path=p.get("manifestPath") or ".",
                    dockerfile_path=p.get("dockerfilePath") or "",
                    image_tag=p.get("imageTag") or "",
                    git_integration_id=mapped_git_id,
                    verified_remote_sha=p.get("verifiedRemoteSha"),
                    last_run_number=int(p.get("lastRunNumber") or 0),
                    status=p.get("status") or "Ready",
                    duration_sec=float(p.get("durationSec") or 0.0),
                    triggered_by=p.get("triggeredBy") or resolved_owner,
                    last_run_at=p.get("lastRunAt") or now_iso,
                    stages_json=list(p.get("stages") or []),
                    recent_runs_json=list(p.get("recentRuns") or []),
                )
            )

        # Phase 3 RBAC groups, policies, and policy bindings (with ID remapping)
        grp_id_map: Dict[str, str] = {}
        seen_group_names: set[str] = set()
        for g in data.get("groups") or []:
            old_gid = str(g.get("id") or "")
            raw_gname = (g.get("name") or "Group").strip() or "Group"
            gname = raw_gname
            while gname in seen_group_names:
                gname = f"{raw_gname[:110]}-{secrets.token_hex(2)}"
            seen_group_names.add(gname)

            new_gid = f"grp-{uuid.uuid4().hex[:10]}"
            if old_gid:
                grp_id_map[old_gid] = new_gid
            session.add(
                OrgGroupRecord(
                    id=new_gid,
                    org_id=new_org_id,
                    name=gname,
                    description=g.get("description") or "",
                )
            )
            session.flush()
            seen_gm: set[str] = set()
            for member_email in g.get("members") or []:
                norm_em = normalize_email(member_email)
                if not norm_em or norm_em in seen_gm:
                    continue
                seen_gm.add(norm_em)
                session.add(
                    OrgGroupMemberRecord(
                        group_id=new_gid,
                        user_email=norm_em,
                    )
                )

        pol_id_map: Dict[str, str] = {}
        seen_policy_names: set[str] = set()
        for pol in data.get("policies") or []:
            old_pid = str(pol.get("id") or "")
            raw_pname = (pol.get("name") or "Policy").strip() or "Policy"
            pname = raw_pname
            while pname in seen_policy_names:
                pname = f"{raw_pname[:110]}-{secrets.token_hex(2)}"
            seen_policy_names.add(pname)

            new_pid = f"pol-{uuid.uuid4().hex[:10]}"
            if old_pid:
                pol_id_map[old_pid] = new_pid
            session.add(
                OrgAccessPolicyRecord(
                    id=new_pid,
                    org_id=new_org_id,
                    name=pname,
                    description=pol.get("description") or "",
                    rules_json=list(pol.get("rules") or []),
                )
            )
        session.flush()

        binding_count = 0
        seen_bindings: set[tuple[str, str, str]] = set()
        valid_new_pids = set(pol_id_map.values())
        valid_new_gids = set(grp_id_map.values())
        for b in data.get("policyBindings") or []:
            old_pol_id = str(b.get("policyId") or "")
            mapped_pid = pol_id_map.get(old_pol_id)
            if not mapped_pid or mapped_pid not in valid_new_pids:
                continue
            subj_type = (b.get("subjectType") or "user").strip().lower()
            if subj_type not in ("user", "group"):
                continue
            raw_subj_id = str(b.get("subjectId") or "")
            if subj_type == "group":
                subj_id = grp_id_map.get(raw_subj_id, "")
                if not subj_id or subj_id not in valid_new_gids:
                    continue
            else:
                subj_id = normalize_email(raw_subj_id)
                if not subj_id:
                    continue
            b_key = (mapped_pid, subj_type, subj_id)
            if b_key in seen_bindings:
                continue
            seen_bindings.add(b_key)
            session.add(
                OrgPolicyBindingRecord(
                    id=f"bnd-{uuid.uuid4().hex[:10]}",
                    org_id=new_org_id,
                    policy_id=mapped_pid,
                    subject_type=subj_type,
                    subject_id=subj_id,
                )
            )
            binding_count += 1

        session.flush()
        return {
            "organization": serialize_org(org, owner_mem),
            "importedCounts": {
                "members": len(seen_members),
                "awsConnections": sum(1 for r in skip_reasons if r is None),
                "integrations": len(int_items),
                "guardrailRules": len(data.get("guardrailRules") or []),
                "clusterStates": len(data.get("clusterStates") or []),
                "pipelines": len(data.get("pipelines") or []),
                "approvals": len(data.get("approvals") or []),
                "pendingResources": len(data.get("pendingResources") or []),
                "groups": len(grp_id_map),
                "policies": len(pol_id_map),
                "policyBindings": binding_count,
            },
            # Connectors skipped by the pre-validation pass (account already connected, or a
            # duplicate within this same bundle). Reported so the import UI can surface them;
            # carries only the bundle item's own name/account, never holding-workspace details.
            "skippedAwsConnections": skipped,
        }


@router.post("/api/orgs/{org_id}/export")
async def export_org_endpoint(org_id: str, payload: OrgExportRequest, request: Request) -> Dict[str, Any]:
    caller_email = await resolve_caller_email(request, allow_default_email=False)
    return await asyncio.to_thread(
        export_org_bundle,
        org_id,
        caller_email,
        include_secrets=payload.includeSecrets,
        passphrase=payload.passphrase,
    )


@router.post("/api/orgs/import", status_code=201)
async def import_org_endpoint(request: Request, payload: Dict[str, Any] = Body(...)) -> Dict[str, Any]:
    caller_email = await resolve_caller_email(request, allow_default_email=False)
    if "bundle" in payload and isinstance(payload["bundle"], dict):
        bundle = payload["bundle"]
    elif payload.get("schemaVersion") == BUNDLE_SCHEMA_VERSION:
        bundle = payload
    else:
        bundle = payload.get("bundle") if isinstance(payload.get("bundle"), dict) else {}

    passphrase = payload.get("passphrase")
    target_name = payload.get("targetName") or payload.get("name")
    target_slug = payload.get("targetSlug") or payload.get("slug")

    return await asyncio.to_thread(
        import_org_bundle,
        bundle,
        passphrase=passphrase,
        owner_email=caller_email,
        target_name=target_name,
        target_slug=target_slug,
    )


def _cli_main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="Tesserak organization bundle portability CLI.")
    sub = parser.add_subparsers(dest="command", required=True)
    imp = sub.add_parser("import", help="Import an organization bundle JSON into PostgreSQL/SQLite.")
    imp.add_argument("bundle_path", help="Path to the exported bundle JSON file.")
    imp.add_argument("--passphrase", default=None, help="Passphrase if bundle includes encrypted secrets.")
    imp.add_argument("--owner", default=None, help="Owner email to assign to imported workspace.")
    imp.add_argument("--name", default=None, help="Override imported organization name.")
    imp.add_argument("--slug", default=None, help="Override imported organization slug (returns error on collision).")

    args = parser.parse_args(argv)
    if args.command == "import":
        raw_path = Path(args.bundle_path)
        bundle = json.loads(raw_path.read_text(encoding="utf-8"))
        db_mgr = get_db()
        result = import_org_bundle(
            bundle,
            passphrase=args.passphrase,
            owner_email=args.owner,
            target_name=args.name,
            target_slug=args.slug,
            db=db_mgr,
        )
        print(json.dumps(result, indent=2))
        return 0
    return 1


if __name__ == "__main__":
    sys.exit(_cli_main())
