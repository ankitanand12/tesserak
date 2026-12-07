from __future__ import annotations

import asyncio
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
import hashlib
import json
import secrets
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple
import uuid

from fastapi import APIRouter, HTTPException, Query, Request
from pydantic import BaseModel, Field

from auth import _is_valid_email_syntax
from db import (
    DatabaseManager,
    OrgAccessPolicyRecord,
    OrgGroupMemberRecord,
    OrgGroupRecord,
    OrgInviteRecord,
    OrgMembershipRecord,
    OrgPolicyBindingRecord,
    OrganizationRecord,
    get_db,
    normalize_email,
)
from org_context import resolve_caller_email

router = APIRouter(tags=["RBAC & Access Control"])

VALID_BASE_ROLES: Tuple[str, ...] = ("owner", "admin", "operator", "viewer", "custom")
VALID_K8S_ACTIONS: Tuple[str, ...] = ("view", "logs", "exec", "create", "edit", "delete", "admin")
NON_ADMIN_K8S_ACTIONS: Tuple[str, ...] = ("view", "logs", "exec", "create", "edit", "delete")

_ADMIN_PLATFORM_SCOPES: List[str] = [
    "clusters:read",
    "clusters:write",
    "clusters:sync",
    "clusters:nodegroups",
    "clusters:addons",
    "resources:read",
    "resources:write",
    "pipelines:read",
    "pipelines:write",
    "pipelines:trigger",
    "guardrails:read",
    "guardrails:write",
    "approvals:read",
    "approvals:decide",
    "connectors:read",
    "connectors:write",
    "integrations:read",
    "integrations:write",
    "org:read",
    "org:write",
    "members:read",
    "members:manage",
    "groups:read",
    "groups:manage",
    "policies:read",
    "policies:manage",
]

_OPERATOR_PLATFORM_SCOPES: List[str] = [
    "clusters:read",
    "clusters:sync",
    "clusters:nodegroups",
    "clusters:addons",
    "resources:read",
    "resources:write",
    "pipelines:read",
    "pipelines:trigger",
    "guardrails:read",
    "approvals:read",
    "connectors:read",
    "integrations:read",
    "org:read",
    "members:read",
    "groups:read",
    "policies:read",
]

BASE_ROLE_PRESETS: Dict[str, Dict[str, Any]] = {
    "owner": {
        "platformScopes": ["*"],
        "rules": [
            {
                "effect": "allow",
                "clusters": ["*"],
                "namespaces": ["*"],
                "k8sResources": ["*"],
                "actions": ["view", "logs", "exec", "create", "edit", "delete", "admin"],
                "platformScopes": ["*"],
            }
        ],
    },
    "admin": {
        "platformScopes": list(_ADMIN_PLATFORM_SCOPES),
        "rules": [
            {
                "effect": "allow",
                "clusters": ["*"],
                "namespaces": ["*"],
                "k8sResources": ["*"],
                "actions": ["view", "logs", "exec", "create", "edit", "delete", "admin"],
                "platformScopes": list(_ADMIN_PLATFORM_SCOPES),
            }
        ],
    },
    "operator": {
        "platformScopes": list(_OPERATOR_PLATFORM_SCOPES),
        "rules": [
            {
                "effect": "allow",
                "clusters": ["*"],
                "namespaces": ["*"],
                "k8sResources": ["*"],
                "actions": ["view", "logs", "exec", "create", "edit", "delete"],
                "platformScopes": list(_OPERATOR_PLATFORM_SCOPES),
            }
        ],
    },
    "viewer": {
        "platformScopes": ["*:read"],
        "rules": [
            {
                "effect": "allow",
                "clusters": ["*"],
                "namespaces": ["*"],
                "k8sResources": ["*"],
                "actions": ["view", "logs"],
                "platformScopes": ["*:read"],
            }
        ],
    },
    "custom": {
        "platformScopes": [],
        "rules": [],
    },
}

_RESOURCE_ALIASES: Dict[str, str] = {
    "pod": "pods",
    "po": "pods",
    "secret": "secrets",
    "configmap": "configmaps",
    "cm": "configmaps",
    "service": "services",
    "svc": "services",
    "endpoint": "endpoints",
    "ep": "endpoints",
    "deployment": "deployments",
    "deploy": "deployments",
    "replicaset": "replicasets",
    "rs": "replicasets",
    "statefulset": "statefulsets",
    "sts": "statefulsets",
    "daemonset": "daemonsets",
    "ds": "daemonsets",
    "job": "jobs",
    "cronjob": "cronjobs",
    "cj": "cronjobs",
    "ingress": "ingresses",
    "ing": "ingresses",
    "networkpolicy": "networkpolicies",
    "netpol": "networkpolicies",
    "serviceaccount": "serviceaccounts",
    "sa": "serviceaccounts",
    "persistentvolumeclaim": "persistentvolumeclaims",
    "pvc": "persistentvolumeclaims",
    "persistentvolume": "persistentvolumes",
    "pv": "persistentvolumes",
    "storageclass": "storageclasses",
    "sc": "storageclasses",
    "node": "nodes",
    "no": "nodes",
    "namespace": "namespaces",
    "ns": "namespaces",
    "event": "events",
    "ev": "events",
    "role": "roles",
    "rolebinding": "rolebindings",
    "clusterrole": "clusterroles",
    "clusterrolebinding": "clusterrolebindings",
    "horizontalpodautoscaler": "horizontalpodautoscalers",
    "hpa": "horizontalpodautoscalers",
    "poddisruptionbudget": "poddisruptionbudgets",
    "pdb": "poddisruptionbudgets",
    "customresourcedefinition": "customresourcedefinitions",
    "crd": "customresourcedefinitions",
    "lease": "leases",
    "logs": "pods/log",
    "log": "pods/log",
    "pod/log": "pods/log",
    "pod/logs": "pods/log",
    "pods/logs": "pods/log",
    "exec": "pods/exec",
    "pod/exec": "pods/exec",
    "ephemeralcontainers": "pods/ephemeralcontainers",
    "pod/ephemeralcontainers": "pods/ephemeralcontainers",
}

_ACTION_ALIASES: Dict[str, str] = {
    "get": "view",
    "list": "view",
    "watch": "view",
    "read": "view",
    "log": "logs",
    "patch": "edit",
    "update": "edit",
    "apply": "edit",
}

# (apiGroup, resource, namespaced)
K8S_RESOURCE_CATALOG: Tuple[Tuple[str, str, bool], ...] = (
    ("", "pods", True),
    ("", "services", True),
    ("", "endpoints", True),
    ("", "configmaps", True),
    ("", "secrets", True),
    ("", "serviceaccounts", True),
    ("", "persistentvolumeclaims", True),
    ("", "events", True),
    ("", "replicationcontrollers", True),
    ("", "resourcequotas", True),
    ("", "limitranges", True),
    ("", "nodes", False),
    ("", "namespaces", False),
    ("", "persistentvolumes", False),
    ("apps", "deployments", True),
    ("apps", "replicasets", True),
    ("apps", "statefulsets", True),
    ("apps", "daemonsets", True),
    ("batch", "jobs", True),
    ("batch", "cronjobs", True),
    ("networking.k8s.io", "ingresses", True),
    ("networking.k8s.io", "networkpolicies", True),
    ("networking.k8s.io", "ingressclasses", False),
    ("rbac.authorization.k8s.io", "roles", True),
    ("rbac.authorization.k8s.io", "rolebindings", True),
    ("rbac.authorization.k8s.io", "clusterroles", False),
    ("rbac.authorization.k8s.io", "clusterrolebindings", False),
    ("metrics.k8s.io", "pods", True),
    ("metrics.k8s.io", "nodes", False),
    ("storage.k8s.io", "storageclasses", False),
    ("autoscaling", "horizontalpodautoscalers", True),
    ("policy", "poddisruptionbudgets", True),
    ("apiextensions.k8s.io", "customresourcedefinitions", False),
    ("coordination.k8s.io", "leases", True),
)

_KNOWN_RESOURCE_GROUPS: Dict[str, List[Tuple[str, bool]]] = {}
for _grp, _res, _ns_scoped in K8S_RESOURCE_CATALOG:
    _KNOWN_RESOURCE_GROUPS.setdefault(_res, []).append((_grp, _ns_scoped))


@dataclass(frozen=True)
class EffectivePermissions:
    org_id: str
    user_email: str
    base_role: str
    group_ids: List[str]
    group_names: List[str]
    platform_scopes: List[str]
    deny_platform_scopes: List[str]
    allow_rules: List[Dict[str, Any]]
    deny_rules: List[Dict[str, Any]]
    policy_fingerprint: str
    is_cluster_admin: bool


def _normalize_resource_name(resource: Optional[str]) -> str:
    raw = (resource or "").strip().lower()
    if not raw:
        return ""
    if raw == "*":
        return "*"
    return _RESOURCE_ALIASES.get(raw, raw)


def _normalize_action_name(action: Optional[str]) -> str:
    raw = (action or "").strip().lower()
    if not raw:
        return ""
    if raw == "*":
        return "*"
    return _ACTION_ALIASES.get(raw, raw)


def _clean_str_list(values: Any, *, normalizer: Optional[Any] = None) -> List[str]:
    if not isinstance(values, (list, tuple, set)):
        return []
    seen: set[str] = set()
    out: List[str] = []
    for item in values:
        if not isinstance(item, str):
            continue
        val = item.strip()
        if normalizer is not None:
            val = normalizer(val)
        if not val or val in seen:
            continue
        seen.add(val)
        out.append(val)
    return sorted(out)


def normalize_policy_rule(rule: Dict[str, Any]) -> Dict[str, Any]:
    raw_effect = str(rule.get("effect") or "allow").strip().lower()
    effect = "deny" if raw_effect == "deny" else "allow"
    return {
        "effect": effect,
        "clusters": _clean_str_list(rule.get("clusters")),
        "namespaces": _clean_str_list(rule.get("namespaces"), normalizer=lambda s: s.lower()),
        "k8sResources": _clean_str_list(rule.get("k8sResources"), normalizer=_normalize_resource_name),
        "actions": _clean_str_list(rule.get("actions"), normalizer=_normalize_action_name),
        "platformScopes": _clean_str_list(rule.get("platformScopes"), normalizer=lambda s: s.lower()),
    }


def _rule_sort_key(rule: Dict[str, Any]) -> str:
    return json.dumps(rule, sort_keys=True, separators=(",", ":"), ensure_ascii=True)


def _dedupe_rules(rules: Iterable[Dict[str, Any]]) -> List[Dict[str, Any]]:
    by_key: Dict[str, Dict[str, Any]] = {}
    for rule in rules:
        norm = normalize_policy_rule(rule)
        by_key[_rule_sort_key(norm)] = norm
    return [by_key[k] for k in sorted(by_key.keys())]


def _cluster_matches(rule_clusters: Sequence[str], cluster_name: str) -> bool:
    if not rule_clusters:
        return False
    if "*" in rule_clusters:
        return True
    target = (cluster_name or "").strip()
    if not target or target == "*":
        return "*" in rule_clusters
    target_short = target.rsplit("/", 1)[-1] if ":cluster/" in target else target
    for rc in rule_clusters:
        if rc == target or rc == target_short:
            return True
        if ":cluster/" in rc and rc.rsplit("/", 1)[-1] == target_short:
            return True
    return False


def _has_wildcard_namespace(rule_namespaces: Sequence[str]) -> bool:
    return any(isinstance(ns, str) and ns.strip() == "*" for ns in rule_namespaces)


def _namespace_matches(rule_namespaces: Sequence[str], namespace: Optional[str]) -> bool:
    if not rule_namespaces:
        return False
    if _has_wildcard_namespace(rule_namespaces):
        return True
    if namespace is None:
        return False
    clean_ns = namespace.strip().lower()
    if not clean_ns:
        return False
    return any(ns.strip().lower() == clean_ns for ns in rule_namespaces if isinstance(ns, str))


def _resource_matches_allow(
    rule_resources: Sequence[str],
    target_resource: str,
    target_action: str,
) -> bool:
    if not rule_resources:
        return False
    if "*" in rule_resources:
        return True
    if target_resource in rule_resources:
        return True
    if target_resource in ("pods/log", "pods/exec", "pods/ephemeralcontainers"):
        if "pods" in rule_resources:
            return True
    if target_resource == "pods":
        if target_action == "logs" and "pods/log" in rule_resources:
            return True
        if target_action == "exec" and "pods/exec" in rule_resources:
            return True
        if target_action == "edit" and "pods/ephemeralcontainers" in rule_resources:
            return True
    return False


def _resource_matches_deny(
    rule_resources: Sequence[str],
    target_resource: str,
    target_action: str,
) -> bool:
    if not rule_resources:
        return False
    if "*" in rule_resources:
        return True
    if target_resource in rule_resources:
        return True
    if target_resource in ("pods/log", "pods/exec", "pods/ephemeralcontainers"):
        if "pods" in rule_resources:
            return True
    if target_resource == "pods":
        if target_action == "logs" and "pods/log" in rule_resources:
            return True
        if target_action == "exec" and "pods/exec" in rule_resources:
            return True
    return False


def _action_matches_allow(rule_actions: Sequence[str], target_action: str) -> bool:
    if not rule_actions:
        return False
    if "*" in rule_actions or "admin" in rule_actions:
        return True
    return target_action in rule_actions


def _action_matches_deny(rule_actions: Sequence[str], target_action: str) -> bool:
    if not rule_actions:
        return False
    if "*" in rule_actions:
        return True
    return target_action in rule_actions


def _scope_matches(pattern: str, target: str) -> bool:
    pat = (pattern or "").strip().lower()
    tgt = (target or "").strip().lower()
    if not pat or not tgt:
        return False
    if pat == "*" or pat == tgt:
        return True
    if pat.startswith("*:") and tgt.endswith(pat[1:]):
        return True
    if pat.endswith(":*") and tgt.startswith(pat[:-1]):
        return True
    return False


def _rule_grants_cluster_admin(rule: Dict[str, Any], cluster_name: Optional[str] = None) -> bool:
    clusters = rule.get("clusters") or []
    if cluster_name is None:
        cluster_ok = "*" in clusters
    else:
        cluster_ok = _cluster_matches(clusters, cluster_name)
    return (
        cluster_ok
        and "*" in (rule.get("namespaces") or [])
        and "*" in (rule.get("k8sResources") or [])
        and ("admin" in (rule.get("actions") or []) or "*" in (rule.get("actions") or []))
    )


def _rule_touches_k8s(rule: Dict[str, Any]) -> bool:
    return bool(
        (rule.get("clusters") or [])
        and (rule.get("namespaces") or [])
        and (rule.get("k8sResources") or [])
        and (rule.get("actions") or [])
    )


def _compute_fingerprint(
    org_id: str,
    base_role: str,
    group_ids: Sequence[str],
    allow_rules: Sequence[Dict[str, Any]],
    deny_rules: Sequence[Dict[str, Any]],
) -> str:
    payload = {
        "org_id": org_id,
        "base_role": base_role,
        "group_ids": sorted(group_ids),
        "allow_rules": sorted(allow_rules, key=_rule_sort_key),
        "deny_rules": sorted(deny_rules, key=_rule_sort_key),
    }
    canonical = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=True)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def resolve_effective_permissions(
    org_id: str,
    user_email: str,
    db: Optional[DatabaseManager] = None,
    *,
    session: Optional[Any] = None,
) -> EffectivePermissions:
    clean_org_id = (org_id or "").strip()
    clean_email = normalize_email(user_email)

    def _resolve_in_session(sess: Any) -> EffectivePermissions:
        mem = (
            sess.query(OrgMembershipRecord)
            .filter(
                OrgMembershipRecord.org_id == clean_org_id,
                OrgMembershipRecord.user_email == clean_email,
            )
            .first()
        )
        if mem is None:
            fp = _compute_fingerprint(clean_org_id, "none", [], [], [])
            return EffectivePermissions(
                org_id=clean_org_id,
                user_email=clean_email,
                base_role="none",
                group_ids=[],
                group_names=[],
                platform_scopes=[],
                deny_platform_scopes=[],
                allow_rules=[],
                deny_rules=[],
                policy_fingerprint=fp,
                is_cluster_admin=False,
            )

        base_role = mem.base_role if mem.base_role in BASE_ROLE_PRESETS else "custom"
        preset = BASE_ROLE_PRESETS[base_role]

        group_rows = (
            sess.query(OrgGroupRecord)
            .join(OrgGroupMemberRecord, OrgGroupMemberRecord.group_id == OrgGroupRecord.id)
            .filter(
                OrgGroupRecord.org_id == clean_org_id,
                OrgGroupMemberRecord.user_email == clean_email,
            )
            .order_by(OrgGroupRecord.name.asc(), OrgGroupRecord.id.asc())
            .all()
        )
        group_ids = [g.id for g in group_rows]
        group_names = [g.name for g in group_rows]

        binding_query = (
            sess.query(OrgAccessPolicyRecord)
            .join(OrgPolicyBindingRecord, OrgPolicyBindingRecord.policy_id == OrgAccessPolicyRecord.id)
            .filter(OrgPolicyBindingRecord.org_id == clean_org_id)
        )
        if group_ids:
            from sqlalchemy import and_, or_

            binding_query = binding_query.filter(
                or_(
                    and_(
                        OrgPolicyBindingRecord.subject_type == "user",
                        OrgPolicyBindingRecord.subject_id == clean_email,
                    ),
                    and_(
                        OrgPolicyBindingRecord.subject_type == "group",
                        OrgPolicyBindingRecord.subject_id.in_(group_ids),
                    ),
                )
            )
        else:
            binding_query = binding_query.filter(
                OrgPolicyBindingRecord.subject_type == "user",
                OrgPolicyBindingRecord.subject_id == clean_email,
            )
        policy_rows = binding_query.all()

        raw_allow: List[Dict[str, Any]] = list(preset.get("rules") or [])
        raw_deny: List[Dict[str, Any]] = []
        allow_scopes: set[str] = {s.lower() for s in (preset.get("platformScopes") or []) if s}
        deny_scopes: set[str] = set()

        for pol in policy_rows:
            for rule in list(pol.rules_json or []):
                if not isinstance(rule, dict):
                    continue
                norm = normalize_policy_rule(rule)
                if norm["effect"] == "deny":
                    raw_deny.append(norm)
                    deny_scopes.update(norm["platformScopes"])
                else:
                    raw_allow.append(norm)
                    allow_scopes.update(norm["platformScopes"])

        allow_rules = _dedupe_rules(raw_allow)
        deny_rules = _dedupe_rules(raw_deny)
        platform_scopes = sorted(allow_scopes)
        deny_platform_scopes = sorted(deny_scopes)
        sorted_group_ids = sorted(group_ids)
        group_name_map = {g.id: g.name for g in group_rows}
        sorted_group_names = [group_name_map[gid] for gid in sorted_group_ids]

        is_cluster_admin = any(_rule_grants_cluster_admin(r) for r in allow_rules) and not any(
            _rule_touches_k8s(d) for d in deny_rules
        )
        fp = _compute_fingerprint(clean_org_id, base_role, sorted_group_ids, allow_rules, deny_rules)

        return EffectivePermissions(
            org_id=clean_org_id,
            user_email=clean_email,
            base_role=base_role,
            group_ids=sorted_group_ids,
            group_names=sorted_group_names,
            platform_scopes=platform_scopes,
            deny_platform_scopes=deny_platform_scopes,
            allow_rules=allow_rules,
            deny_rules=deny_rules,
            policy_fingerprint=fp,
            is_cluster_admin=is_cluster_admin,
        )

    if session is not None:
        return _resolve_in_session(session)

    db_mgr = db or get_db()
    with db_mgr.session_scope() as scoped:
        return _resolve_in_session(scoped)


def serialize_effective_permissions(eff: EffectivePermissions) -> Dict[str, Any]:
    return {
        "orgId": eff.org_id,
        "userEmail": eff.user_email,
        "baseRole": eff.base_role,
        "groupIds": list(eff.group_ids),
        "groupNames": list(eff.group_names),
        "groups": [{"id": gid, "name": gname} for gid, gname in zip(eff.group_ids, eff.group_names)],
        "platformScopes": list(eff.platform_scopes),
        "denyPlatformScopes": list(eff.deny_platform_scopes),
        "allowRules": list(eff.allow_rules),
        "denyRules": list(eff.deny_rules),
        "policyFingerprint": eff.policy_fingerprint,
        "isClusterAdmin": bool(eff.is_cluster_admin),
    }


def can_platform_permission(effective: EffectivePermissions, scope: str) -> bool:
    target = (scope or "").strip().lower()
    if not target:
        return False
    for d in effective.deny_platform_scopes:
        if _scope_matches(d, target):
            return False
    for a in effective.platform_scopes:
        if _scope_matches(a, target):
            return True
    return False


def require_platform_permission(effective: EffectivePermissions, scope: str) -> None:
    if not can_platform_permission(effective, scope):
        raise HTTPException(
            status_code=403,
            detail=f"Permission denied: missing platform scope '{scope}'.",
        )


def can_k8s_permission(
    effective: EffectivePermissions,
    cluster_name: str,
    namespace: Optional[str],
    resource: str,
    action: str,
) -> bool:
    norm_res = _normalize_resource_name(resource)
    norm_act = _normalize_action_name(action)
    if not norm_res or not norm_act:
        return False

    # Explicit deny always wins over allow
    for rule in effective.deny_rules:
        if (
            _cluster_matches(rule.get("clusters") or [], cluster_name)
            and _namespace_matches(rule.get("namespaces") or [], namespace)
            and _resource_matches_deny(rule.get("k8sResources") or [], norm_res, norm_act)
            and _action_matches_deny(rule.get("actions") or [], norm_act)
        ):
            return False

    for rule in effective.allow_rules:
        if (
            _cluster_matches(rule.get("clusters") or [], cluster_name)
            and _namespace_matches(rule.get("namespaces") or [], namespace)
            and _resource_matches_allow(rule.get("k8sResources") or [], norm_res, norm_act)
            and _action_matches_allow(rule.get("actions") or [], norm_act)
        ):
            return True

    return False


def require_k8s_permission(
    effective: EffectivePermissions,
    cluster_name: str,
    namespace: Optional[str],
    resource: str,
    action: str,
) -> None:
    if not can_k8s_permission(effective, cluster_name, namespace, resource, action):
        ns_label = namespace or "<cluster>"
        raise HTTPException(
            status_code=403,
            detail=f"Permission denied for '{action}' on '{resource}' in {cluster_name}/{ns_label}.",
        )


def is_namespace_restricted(
    effective: EffectivePermissions,
    cluster_name: str,
    resource: Optional[str] = None,
    action: str = "view",
) -> bool:
    if resource is None:
        has_wildcard_ns_allow = any(
            _cluster_matches(r.get("clusters") or [], cluster_name)
            and _has_wildcard_namespace(r.get("namespaces") or [])
            and bool(r.get("k8sResources"))
            and bool(r.get("actions"))
            for r in effective.allow_rules
        )
        if not has_wildcard_ns_allow:
            return True

        for d in effective.deny_rules:
            if not _cluster_matches(d.get("clusters") or [], cluster_name):
                continue
            if not _rule_touches_k8s(d):
                continue
            ns_list = d.get("namespaces") or []
            if ns_list and not _has_wildcard_namespace(ns_list):
                return True
        return False

    norm_res = _normalize_resource_name(resource)
    norm_act = _normalize_action_name(action)
    if not norm_res or not norm_act:
        return True

    has_wildcard_ns_allow = any(
        _cluster_matches(r.get("clusters") or [], cluster_name)
        and _has_wildcard_namespace(r.get("namespaces") or [])
        and _resource_matches_allow(r.get("k8sResources") or [], norm_res, norm_act)
        and _action_matches_allow(r.get("actions") or [], norm_act)
        for r in effective.allow_rules
    )
    if not has_wildcard_ns_allow:
        return True

    for d in effective.deny_rules:
        if not _cluster_matches(d.get("clusters") or [], cluster_name):
            continue
        ns_list = d.get("namespaces") or []
        if (
            ns_list
            and not _has_wildcard_namespace(ns_list)
            and _resource_matches_deny(d.get("k8sResources") or [], norm_res, norm_act)
            and _action_matches_deny(d.get("actions") or [], norm_act)
        ):
            return True
    return False


def filter_allowed_namespaces(
    effective: EffectivePermissions,
    cluster_name: str,
    namespaces: Sequence[str],
    resource: str = "pods",
    action: str = "view",
) -> List[str]:
    allowed: List[str] = []
    for ns in namespaces:
        if isinstance(ns, str) and ns.strip() and can_k8s_permission(effective, cluster_name, ns, resource, action):
            allowed.append(ns)
    return allowed


def _extract_item_namespace(item: Any) -> Optional[str]:
    if isinstance(item, dict):
        meta = item.get("metadata")
        if isinstance(meta, dict) and isinstance(meta.get("namespace"), str) and meta["namespace"].strip():
            return meta["namespace"].strip()
        ns = item.get("namespace")
        if isinstance(ns, str) and ns.strip():
            return ns.strip()
        return None
    meta = getattr(item, "metadata", None)
    if meta is not None:
        ns = getattr(meta, "namespace", None)
        if isinstance(ns, str) and ns.strip():
            return ns.strip()
    ns = getattr(item, "namespace", None)
    if isinstance(ns, str) and ns.strip():
        return ns.strip()
    return None


def filter_allowed_resources(
    effective: EffectivePermissions,
    cluster_name: str,
    items: Sequence[Any],
    resource: str,
    action: str = "view",
) -> List[Any]:
    return [
        item
        for item in items
        if can_k8s_permission(effective, cluster_name, _extract_item_namespace(item), resource, action)
    ]


def _build_policy_rules_for_scope(
    effective: EffectivePermissions,
    cluster_name: str,
    namespace: Optional[str],
    *,
    namespaced_only: bool,
    cluster_scoped_only: bool = False,
) -> List[Dict[str, Any]]:
    # Collect catalog + any explicitly mentioned custom resources in allow rules
    candidates: List[Tuple[str, str, bool]] = list(K8S_RESOURCE_CATALOG)
    known_res_set = {res for _, res, _ in candidates}
    for rule in effective.allow_rules:
        if not _cluster_matches(rule.get("clusters") or [], cluster_name):
            continue
        for res in rule.get("k8sResources") or []:
            if res in ("*", "pods/log", "pods/exec", "pods/ephemeralcontainers") or res in known_res_set:
                continue
            candidates.append(("", res, True))
            known_res_set.add(res)

    grouped_verbs: Dict[Tuple[str, Tuple[str, ...]], set[str]] = {}

    def _add_grant(api_group: str, res_name: str, verbs: Sequence[str]) -> None:
        if not verbs:
            return
        key = (api_group, tuple(sorted(set(verbs))))
        grouped_verbs.setdefault(key, set()).add(res_name)

    for api_group, res_name, is_namespaced in candidates:
        if namespaced_only and not is_namespaced:
            continue
        if cluster_scoped_only and is_namespaced:
            continue
        check_ns = namespace if is_namespaced else None
        verbs: set[str] = set()
        if can_k8s_permission(effective, cluster_name, check_ns, res_name, "view"):
            verbs.update(("get", "list", "watch"))
        if can_k8s_permission(effective, cluster_name, check_ns, res_name, "create"):
            verbs.add("create")
        if can_k8s_permission(effective, cluster_name, check_ns, res_name, "edit"):
            verbs.update(("update", "patch"))
        if can_k8s_permission(effective, cluster_name, check_ns, res_name, "delete"):
            verbs.add("delete")
        _add_grant(api_group, res_name, sorted(verbs))

    # Subresources for pods (core apiGroup "")
    if not cluster_scoped_only:
        subresource_ns = namespace if namespace is not None else "default"
        if can_k8s_permission(effective, cluster_name, subresource_ns, "pods/log", "logs"):
            _add_grant("", "pods/log", ["get", "list"])
        if can_k8s_permission(effective, cluster_name, subresource_ns, "pods/exec", "exec"):
            _add_grant("", "pods/exec", ["create", "get"])
        if can_k8s_permission(effective, cluster_name, subresource_ns, "pods/ephemeralcontainers", "edit"):
            _add_grant("", "pods/ephemeralcontainers", ["update", "patch"])

    rules: List[Dict[str, Any]] = []
    for (api_group, verbs_tuple) in sorted(grouped_verbs.keys(), key=lambda k: (k[0], k[1])):
        rules.append(
            {
                "apiGroups": [api_group],
                "resources": sorted(grouped_verbs[(api_group, verbs_tuple)]),
                "verbs": list(verbs_tuple),
            }
        )
    return rules


def compile_k8s_rbac_rules(
    effective: EffectivePermissions,
    cluster_name: str,
    known_namespaces: Optional[Sequence[str]] = None,
) -> Dict[str, Any]:
    matching_denies = [
        d
        for d in effective.deny_rules
        if _cluster_matches(d.get("clusters") or [], cluster_name) and _rule_touches_k8s(d)
    ]
    matching_allows = [
        r
        for r in effective.allow_rules
        if _cluster_matches(r.get("clusters") or [], cluster_name) and _rule_touches_k8s(r)
    ]
    has_ns_specific_allow = any(
        isinstance(ns, str) and bool(ns.strip()) and ns.strip() != "*"
        for r in matching_allows
        for ns in (r.get("namespaces") or [])
    )
    has_ns_specific_deny = any(
        isinstance(ns, str) and bool(ns.strip()) and ns.strip() != "*"
        for d in matching_denies
        for ns in (d.get("namespaces") or [])
    )
    has_cluster_admin_allow = any(_rule_grants_cluster_admin(r, cluster_name) for r in effective.allow_rules)

    if has_cluster_admin_allow and not matching_denies:
        return {
            "isClusterAdmin": True,
            "clusterWide": True,
            "namespaces": {},
            "clusterRules": [{"apiGroups": ["*"], "resources": ["*"], "verbs": ["*"]}],
        }

    ns_restricted = is_namespace_restricted(effective, cluster_name)
    if not ns_restricted and not has_ns_specific_allow and not has_ns_specific_deny:
        # Cluster-wide non-admin (or resource-deny-subtracted): never emit resources: ["*"]
        cluster_rules = _build_policy_rules_for_scope(
            effective,
            cluster_name,
            "default",
            namespaced_only=False,
        )
        return {
            "isClusterAdmin": False,
            "clusterWide": True,
            "namespaces": {},
            "clusterRules": cluster_rules,
        }

    # Namespace-scoped compilation (also handles mixed wildcard + namespace-specific allow rules)
    candidate_ns: set[str] = set()
    if known_namespaces:
        for ns in known_namespaces:
            if isinstance(ns, str):
                clean_ns = ns.strip().lower()
                if clean_ns and clean_ns != "*":
                    candidate_ns.add(clean_ns)
    elif not ns_restricted:
        candidate_ns.add("default")
    for r in matching_allows:
        for ns in r.get("namespaces") or []:
            if isinstance(ns, str):
                clean_ns = ns.strip().lower()
                if clean_ns and clean_ns != "*":
                    candidate_ns.add(clean_ns)

    namespaces_out: Dict[str, List[Dict[str, Any]]] = {}
    for ns in sorted(candidate_ns):
        ns_rules = _build_policy_rules_for_scope(
            effective,
            cluster_name,
            ns,
            namespaced_only=True,
        )
        if ns_rules:
            namespaces_out[ns] = ns_rules

    cluster_rules_out: List[Dict[str, Any]] = []
    if not ns_restricted:
        wildcard_only_eff = EffectivePermissions(
            org_id=effective.org_id,
            user_email=effective.user_email,
            base_role=effective.base_role,
            group_ids=list(effective.group_ids),
            group_names=list(effective.group_names),
            platform_scopes=list(effective.platform_scopes),
            deny_platform_scopes=list(effective.deny_platform_scopes),
            allow_rules=[r for r in effective.allow_rules if _has_wildcard_namespace(r.get("namespaces") or [])],
            deny_rules=[d for d in effective.deny_rules if _has_wildcard_namespace(d.get("namespaces") or [])],
            policy_fingerprint=effective.policy_fingerprint,
            is_cluster_admin=effective.is_cluster_admin,
        )
        cluster_rules_out = _build_policy_rules_for_scope(
            wildcard_only_eff,
            cluster_name,
            None,
            namespaced_only=False,
            cluster_scoped_only=True,
        )

    return {
        "isClusterAdmin": False,
        "clusterWide": False,
        "namespaces": namespaces_out,
        "clusterRules": cluster_rules_out,
    }


# ---------------------------------------------------------------------------
# FastAPI Pydantic Schemas & Serialization Helpers
# ---------------------------------------------------------------------------


class MemberPatchRequest(BaseModel):
    baseRole: str = Field(..., min_length=1, max_length=32)


class InviteCreateRequest(BaseModel):
    email: str = Field(..., min_length=3, max_length=255)
    baseRole: str = Field(default="viewer", max_length=32)
    groupIds: List[str] = Field(default_factory=list)
    expiresInHours: int = Field(default=168, ge=1, le=24 * 90)


class InviteAcceptRequest(BaseModel):
    inviteId: Optional[str] = None
    token: Optional[str] = None


class GroupCreateRequest(BaseModel):
    name: str = Field(..., min_length=1, max_length=128)
    description: str = Field(default="", max_length=2000)
    members: List[str] = Field(default_factory=list)


class GroupPatchRequest(BaseModel):
    name: Optional[str] = Field(default=None, min_length=1, max_length=128)
    description: Optional[str] = Field(default=None, max_length=2000)


class GroupMembersPutRequest(BaseModel):
    members: List[str] = Field(default_factory=list)


class PolicyRuleSchema(BaseModel):
    effect: str = Field(default="allow")
    clusters: List[str] = Field(default_factory=list)
    namespaces: List[str] = Field(default_factory=list)
    k8sResources: List[str] = Field(default_factory=list)
    actions: List[str] = Field(default_factory=list)
    platformScopes: List[str] = Field(default_factory=list)


class PolicyCreateRequest(BaseModel):
    name: str = Field(..., min_length=1, max_length=128)
    description: str = Field(default="", max_length=2000)
    rules: List[PolicyRuleSchema] = Field(default_factory=list)


class PolicyPatchRequest(BaseModel):
    name: Optional[str] = Field(default=None, min_length=1, max_length=128)
    description: Optional[str] = Field(default=None, max_length=2000)
    rules: Optional[List[PolicyRuleSchema]] = None


class PolicyBindingCreateRequest(BaseModel):
    policyId: str = Field(..., min_length=1, max_length=64)
    subjectType: str = Field(..., min_length=1, max_length=16)
    subjectId: str = Field(..., min_length=1, max_length=255)


def _hash_invite_token(raw_token: str) -> str:
    return hashlib.sha256(raw_token.encode("utf-8")).hexdigest()


def _utcnow_naive() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


def _serialize_invite(inv: OrgInviteRecord, org: Optional[OrganizationRecord] = None) -> Dict[str, Any]:
    now = _utcnow_naive()
    eff_status = inv.status
    if eff_status == "pending" and inv.expires_at and inv.expires_at <= now:
        eff_status = "expired"
    out: Dict[str, Any] = {
        "id": inv.id,
        "orgId": inv.org_id,
        "orgName": org.name if org else "",
        "email": inv.email,
        "baseRole": inv.base_role,
        "groupIds": list(inv.group_ids_json or []),
        "status": eff_status,
        "invitedBy": inv.invited_by,
        "expiresAt": inv.expires_at.isoformat() if inv.expires_at else None,
        "createdAt": inv.created_at.isoformat() if inv.created_at else None,
    }
    if org is not None:
        out["orgSlug"] = org.slug
    return out


def _serialize_group(group: OrgGroupRecord, member_emails: Sequence[str]) -> Dict[str, Any]:
    sorted_members = sorted(set(member_emails))
    return {
        "id": group.id,
        "orgId": group.org_id,
        "name": group.name,
        "description": group.description or "",
        "members": sorted_members,
        "memberCount": len(sorted_members),
        "createdAt": group.created_at.isoformat() if group.created_at else None,
    }


def _serialize_policy(pol: OrgAccessPolicyRecord) -> Dict[str, Any]:
    return {
        "id": pol.id,
        "orgId": pol.org_id,
        "name": pol.name,
        "description": pol.description or "",
        "rules": list(pol.rules_json or []),
        "createdAt": pol.created_at.isoformat() if pol.created_at else None,
        "updatedAt": pol.updated_at.isoformat() if pol.updated_at else None,
    }


def _serialize_binding(
    binding: OrgPolicyBindingRecord,
    policy_name: str = "",
) -> Dict[str, Any]:
    return {
        "id": binding.id,
        "orgId": binding.org_id,
        "policyId": binding.policy_id,
        "policyName": policy_name,
        "subjectType": binding.subject_type,
        "subjectId": binding.subject_id,
        "createdAt": binding.created_at.isoformat() if binding.created_at else None,
    }


def _require_org_membership(session: Any, org_id: str, user_email: str) -> Tuple[OrgMembershipRecord, OrganizationRecord]:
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
    return row


def _validate_policy_rules(rules: Sequence[PolicyRuleSchema]) -> List[Dict[str, Any]]:
    normalized: List[Dict[str, Any]] = []
    for r in rules:
        eff = (r.effect or "allow").strip().lower()
        if eff not in ("allow", "deny"):
            raise HTTPException(status_code=422, detail=f"Invalid rule effect '{r.effect}'.")
        for act in r.actions:
            norm_act = _normalize_action_name(act)
            if norm_act != "*" and norm_act not in VALID_K8S_ACTIONS:
                raise HTTPException(status_code=422, detail=f"Invalid K8s action '{act}'.")
        normalized.append(
            normalize_policy_rule(
                {
                    "effect": eff,
                    "clusters": r.clusters,
                    "namespaces": r.namespaces,
                    "k8sResources": r.k8sResources,
                    "actions": r.actions,
                    "platformScopes": r.platformScopes,
                }
            )
        )
    return normalized


# ---------------------------------------------------------------------------
# Invites Cross-Org Endpoints (registered BEFORE /{org_id}/... routes)
# ---------------------------------------------------------------------------


@router.get("/api/orgs/invites/pending")
async def list_my_pending_invites(request: Request) -> Dict[str, Any]:
    caller_email = await resolve_caller_email(request, allow_default_email=False)
    db_mgr = get_db()

    def _sync() -> Dict[str, Any]:
        now = _utcnow_naive()
        with db_mgr.session_scope() as session:
            rows = (
                session.query(OrgInviteRecord, OrganizationRecord)
                .join(OrganizationRecord, OrgInviteRecord.org_id == OrganizationRecord.id)
                .filter(
                    OrgInviteRecord.email == caller_email,
                    OrgInviteRecord.status == "pending",
                )
                .order_by(OrgInviteRecord.created_at.desc())
                .all()
            )
            invites: List[Dict[str, Any]] = []
            for inv, org in rows:
                if inv.expires_at and inv.expires_at <= now:
                    inv.status = "expired"
                    continue
                invites.append(_serialize_invite(inv, org))
            return {"invites": invites}

    return await asyncio.to_thread(_sync)


@router.post("/api/orgs/invites/accept")
async def accept_org_invite(payload: InviteAcceptRequest, request: Request) -> Dict[str, Any]:
    caller_email = await resolve_caller_email(request, allow_default_email=False)
    invite_id = (payload.inviteId or "").strip()
    raw_token = (payload.token or "").strip()
    if not invite_id and not raw_token:
        raise HTTPException(status_code=422, detail="Either inviteId or token is required.")

    db_mgr = get_db()

    def _sync() -> Dict[str, Any]:
        now = _utcnow_naive()
        with db_mgr.session_scope() as session:
            inv: Optional[OrgInviteRecord] = None
            if raw_token:
                token_h = _hash_invite_token(raw_token)
                inv = session.query(OrgInviteRecord).filter(OrgInviteRecord.token_hash == token_h).first()
                if inv is not None and invite_id and inv.id != invite_id:
                    raise HTTPException(status_code=400, detail="Invite ID does not match token.")
            elif invite_id:
                inv = session.get(OrgInviteRecord, invite_id)

            if inv is None:
                raise HTTPException(status_code=404, detail="Invite not found.")

            if normalize_email(inv.email) != caller_email:
                raise HTTPException(status_code=403, detail="This invite belongs to a different email address.")

            if inv.status == "revoked":
                raise HTTPException(status_code=410, detail="This invite has been revoked.")
            if inv.status == "accepted":
                raise HTTPException(status_code=409, detail="This invite has already been accepted.")
            if inv.status == "expired" or (inv.expires_at and inv.expires_at <= now):
                inv.status = "expired"
                session.flush()
                raise HTTPException(status_code=410, detail="This invite has expired.")
            if inv.status != "pending":
                raise HTTPException(status_code=409, detail=f"Invite is in '{inv.status}' state.")

            org = session.get(OrganizationRecord, inv.org_id)
            if org is None:
                raise HTTPException(status_code=404, detail="Target organization no longer exists.")

            target_role = inv.base_role if inv.base_role in VALID_BASE_ROLES else "viewer"
            mem = (
                session.query(OrgMembershipRecord)
                .filter(
                    OrgMembershipRecord.org_id == inv.org_id,
                    OrgMembershipRecord.user_email == caller_email,
                )
                .first()
            )
            if mem is None:
                mem = OrgMembershipRecord(
                    org_id=inv.org_id,
                    user_email=caller_email,
                    base_role=target_role,
                    invited_by=inv.invited_by or inv.org_id,
                )
                session.add(mem)
                session.flush()
            else:
                # Never downgrade an existing owner
                if mem.base_role != "owner":
                    mem.base_role = target_role

            added_groups: List[str] = []
            req_group_ids = [str(gid) for gid in (inv.group_ids_json or []) if gid]
            if req_group_ids:
                valid_groups = {
                    g.id
                    for g in session.query(OrgGroupRecord)
                    .filter(
                        OrgGroupRecord.org_id == inv.org_id,
                        OrgGroupRecord.id.in_(req_group_ids),
                    )
                    .all()
                }
                for gid in req_group_ids:
                    if gid not in valid_groups:
                        continue
                    existing_gm = (
                        session.query(OrgGroupMemberRecord)
                        .filter(
                            OrgGroupMemberRecord.group_id == gid,
                            OrgGroupMemberRecord.user_email == caller_email,
                        )
                        .first()
                    )
                    if existing_gm is None:
                        session.add(OrgGroupMemberRecord(group_id=gid, user_email=caller_email))
                    added_groups.append(gid)

            inv.status = "accepted"
            session.flush()
            return {
                "status": "accepted",
                "orgId": org.id,
                "orgName": org.name,
                "baseRole": mem.base_role,
                "groupIds": added_groups,
            }

    return await asyncio.to_thread(_sync)


# ---------------------------------------------------------------------------
# Effective Access & Preview Endpoints
# ---------------------------------------------------------------------------


@router.get("/api/orgs/{org_id}/access/me")
async def get_my_effective_access(org_id: str, request: Request) -> Dict[str, Any]:
    caller_email = await resolve_caller_email(request, allow_default_email=False)
    db_mgr = get_db()

    def _sync() -> Dict[str, Any]:
        with db_mgr.session_scope() as session:
            _require_org_membership(session, org_id, caller_email)
            eff = resolve_effective_permissions(org_id, caller_email, db=db_mgr, session=session)
            return serialize_effective_permissions(eff)

    return await asyncio.to_thread(_sync)


@router.get("/api/orgs/{org_id}/access/preview")
async def preview_effective_access(
    org_id: str,
    request: Request,
    userEmail: Optional[str] = Query(default=None),
    clusterName: Optional[str] = Query(default=None),
) -> Dict[str, Any]:
    caller_email = await resolve_caller_email(request, allow_default_email=False)
    db_mgr = get_db()

    def _sync() -> Dict[str, Any]:
        with db_mgr.session_scope() as session:
            caller_mem, _ = _require_org_membership(session, org_id, caller_email)
            target_email = normalize_email(userEmail) if userEmail else caller_email
            if target_email != caller_email:
                caller_eff = resolve_effective_permissions(org_id, caller_email, db=db_mgr, session=session)
                if caller_mem.base_role != "owner" and not (
                    can_platform_permission(caller_eff, "policies:manage")
                    or can_platform_permission(caller_eff, "members:manage")
                    or can_platform_permission(caller_eff, "policies:read")
                ):
                    raise HTTPException(status_code=403, detail="Insufficient permissions to preview another member's access.")

            target_mem = (
                session.query(OrgMembershipRecord)
                .filter(
                    OrgMembershipRecord.org_id == org_id,
                    OrgMembershipRecord.user_email == target_email,
                )
                .first()
            )
            if target_mem is None:
                raise HTTPException(status_code=404, detail="Member not found in organization.")

            eff = resolve_effective_permissions(org_id, target_email, db=db_mgr, session=session)
            out = serialize_effective_permissions(eff)
            out["compiledK8s"] = compile_k8s_rbac_rules(eff, clusterName or "*")
            return out

    return await asyncio.to_thread(_sync)


# ---------------------------------------------------------------------------
# Members Endpoints
# ---------------------------------------------------------------------------


@router.get("/api/orgs/{org_id}/members")
async def list_org_members(org_id: str, request: Request) -> Dict[str, Any]:
    caller_email = await resolve_caller_email(request, allow_default_email=False)
    db_mgr = get_db()

    def _sync() -> Dict[str, Any]:
        with db_mgr.session_scope() as session:
            _require_org_membership(session, org_id, caller_email)
            eff = resolve_effective_permissions(org_id, caller_email, db=db_mgr, session=session)
            require_platform_permission(eff, "members:read")

            members = (
                session.query(OrgMembershipRecord)
                .filter(OrgMembershipRecord.org_id == org_id)
                .order_by(OrgMembershipRecord.joined_at.asc(), OrgMembershipRecord.user_email.asc())
                .all()
            )
            group_rows = (
                session.query(OrgGroupRecord, OrgGroupMemberRecord)
                .join(OrgGroupMemberRecord, OrgGroupMemberRecord.group_id == OrgGroupRecord.id)
                .filter(OrgGroupRecord.org_id == org_id)
                .order_by(OrgGroupRecord.name.asc())
                .all()
            )
            groups_by_user: Dict[str, List[Tuple[str, str]]] = {}
            for grp, gm in group_rows:
                groups_by_user.setdefault(gm.user_email, []).append((grp.id, grp.name))

            return {
                "members": [
                    {
                        "orgId": m.org_id,
                        "userEmail": m.user_email,
                        "baseRole": m.base_role,
                        "joinedAt": m.joined_at.isoformat() if m.joined_at else None,
                        "invitedBy": m.invited_by,
                        "groupIds": [gid for gid, _ in groups_by_user.get(m.user_email, [])],
                        "groupNames": [gname for _, gname in groups_by_user.get(m.user_email, [])],
                    }
                    for m in members
                ]
            }

    return await asyncio.to_thread(_sync)


@router.patch("/api/orgs/{org_id}/members/{member_email}")
async def update_org_member_role(
    org_id: str,
    member_email: str,
    payload: MemberPatchRequest,
    request: Request,
) -> Dict[str, Any]:
    caller_email = await resolve_caller_email(request, allow_default_email=False)
    target_role = (payload.baseRole or "").strip().lower()
    if target_role not in VALID_BASE_ROLES:
        raise HTTPException(status_code=422, detail=f"Invalid baseRole '{payload.baseRole}'.")
    target_email = normalize_email(member_email)
    db_mgr = get_db()

    def _sync() -> Dict[str, Any]:
        with db_mgr.session_scope() as session:
            caller_mem, _ = _require_org_membership(session, org_id, caller_email)
            if caller_mem.base_role not in ("owner", "admin"):
                raise HTTPException(status_code=403, detail="Only owners and admins can manage member roles.")
            if caller_mem.base_role != "owner":
                eff = resolve_effective_permissions(org_id, caller_email, db=db_mgr, session=session)
                require_platform_permission(eff, "members:manage")

            target_mem = (
                session.query(OrgMembershipRecord)
                .filter(
                    OrgMembershipRecord.org_id == org_id,
                    OrgMembershipRecord.user_email == target_email,
                )
                .first()
            )
            if target_mem is None:
                raise HTTPException(status_code=404, detail="Member not found in organization.")

            if caller_mem.base_role != "owner" and (target_mem.base_role == "owner" or target_role == "owner"):
                raise HTTPException(status_code=403, detail="Only an organization owner can assign or modify the owner role.")

            if target_mem.base_role == "owner" and target_role != "owner":
                owner_count = (
                    session.query(OrgMembershipRecord)
                    .filter(
                        OrgMembershipRecord.org_id == org_id,
                        OrgMembershipRecord.base_role == "owner",
                    )
                    .count()
                )
                if owner_count <= 1:
                    raise HTTPException(status_code=400, detail="Cannot demote the sole remaining owner of this organization.")

            target_mem.base_role = target_role
            session.flush()
            return {
                "orgId": target_mem.org_id,
                "userEmail": target_mem.user_email,
                "baseRole": target_mem.base_role,
                "joinedAt": target_mem.joined_at.isoformat() if target_mem.joined_at else None,
                "invitedBy": target_mem.invited_by,
            }

    return await asyncio.to_thread(_sync)


@router.delete("/api/orgs/{org_id}/members/{member_email}")
async def remove_org_member(org_id: str, member_email: str, request: Request) -> Dict[str, Any]:
    caller_email = await resolve_caller_email(request, allow_default_email=False)
    target_email = normalize_email(member_email)
    db_mgr = get_db()

    def _sync() -> Dict[str, Any]:
        with db_mgr.session_scope() as session:
            caller_mem, _ = _require_org_membership(session, org_id, caller_email)
            if caller_mem.base_role not in ("owner", "admin"):
                raise HTTPException(status_code=403, detail="Only owners and admins can remove members.")
            if caller_mem.base_role != "owner":
                eff = resolve_effective_permissions(org_id, caller_email, db=db_mgr, session=session)
                require_platform_permission(eff, "members:manage")

            target_mem = (
                session.query(OrgMembershipRecord)
                .filter(
                    OrgMembershipRecord.org_id == org_id,
                    OrgMembershipRecord.user_email == target_email,
                )
                .first()
            )
            if target_mem is None:
                raise HTTPException(status_code=404, detail="Member not found in organization.")

            if caller_mem.base_role != "owner" and target_mem.base_role == "owner":
                raise HTTPException(status_code=403, detail="Only an organization owner can remove an owner.")

            if target_mem.base_role == "owner":
                owner_count = (
                    session.query(OrgMembershipRecord)
                    .filter(
                        OrgMembershipRecord.org_id == org_id,
                        OrgMembershipRecord.base_role == "owner",
                    )
                    .count()
                )
                if owner_count <= 1:
                    raise HTTPException(status_code=400, detail="Cannot remove the sole remaining owner of this organization.")

            group_ids = [
                r[0]
                for r in session.query(OrgGroupRecord.id)
                .filter(OrgGroupRecord.org_id == org_id)
                .all()
            ]
            if group_ids:
                session.query(OrgGroupMemberRecord).filter(
                    OrgGroupMemberRecord.group_id.in_(group_ids),
                    OrgGroupMemberRecord.user_email == target_email,
                ).delete(synchronize_session=False)

            session.query(OrgPolicyBindingRecord).filter(
                OrgPolicyBindingRecord.org_id == org_id,
                OrgPolicyBindingRecord.subject_type == "user",
                OrgPolicyBindingRecord.subject_id == target_email,
            ).delete(synchronize_session=False)

            session.delete(target_mem)
            session.flush()
            return {"status": "deleted", "orgId": org_id, "userEmail": target_email}

    return await asyncio.to_thread(_sync)


# ---------------------------------------------------------------------------
# Org Invites Endpoints
# ---------------------------------------------------------------------------


@router.get("/api/orgs/{org_id}/invites")
async def list_org_invites(org_id: str, request: Request) -> Dict[str, Any]:
    caller_email = await resolve_caller_email(request, allow_default_email=False)
    db_mgr = get_db()

    def _sync() -> Dict[str, Any]:
        now = _utcnow_naive()
        with db_mgr.session_scope() as session:
            caller_mem, org = _require_org_membership(session, org_id, caller_email)
            eff = resolve_effective_permissions(org_id, caller_email, db=db_mgr, session=session)
            if caller_mem.base_role != "owner":
                require_platform_permission(eff, "members:manage")

            rows = (
                session.query(OrgInviteRecord)
                .filter(OrgInviteRecord.org_id == org_id)
                .order_by(OrgInviteRecord.created_at.desc())
                .all()
            )
            for inv in rows:
                if inv.status == "pending" and inv.expires_at and inv.expires_at <= now:
                    inv.status = "expired"
            return {"invites": [_serialize_invite(inv, org) for inv in rows]}

    return await asyncio.to_thread(_sync)


@router.post("/api/orgs/{org_id}/invites", status_code=201)
async def create_org_invite(org_id: str, payload: InviteCreateRequest, request: Request) -> Dict[str, Any]:
    caller_email = await resolve_caller_email(request, allow_default_email=False)
    target_email = (payload.email or "").strip().lower()
    if not _is_valid_email_syntax(target_email):
        raise HTTPException(status_code=422, detail="Enter a valid invite email address.")

    target_role = (payload.baseRole or "viewer").strip().lower()
    if target_role not in VALID_BASE_ROLES:
        raise HTTPException(status_code=422, detail=f"Invalid baseRole '{payload.baseRole}'.")

    db_mgr = get_db()

    def _sync() -> Dict[str, Any]:
        with db_mgr.session_scope() as session:
            caller_mem, org = _require_org_membership(session, org_id, caller_email)
            if org.account_type == "personal":
                raise HTTPException(
                    status_code=400,
                    detail="Personal workspaces are private to a single owner. Create an Organization workspace to invite teammates.",
                )
            eff = resolve_effective_permissions(org_id, caller_email, db=db_mgr, session=session)
            if caller_mem.base_role != "owner":
                require_platform_permission(eff, "members:manage")

            if target_role == "owner" and caller_mem.base_role != "owner":
                raise HTTPException(status_code=403, detail="Only an organization owner can invite another owner.")
            if target_role == "admin" and caller_mem.base_role not in ("owner", "admin"):
                raise HTTPException(
                    status_code=403,
                    detail="Only organization owners or admins can invite an admin.",
                )

            clean_group_ids = list(dict.fromkeys(str(g).strip() for g in payload.groupIds if str(g).strip()))
            if clean_group_ids:
                if caller_mem.base_role != "owner":
                    require_platform_permission(eff, "groups:manage")
                existing_gids = {
                    r[0]
                    for r in session.query(OrgGroupRecord.id)
                    .filter(
                        OrgGroupRecord.org_id == org_id,
                        OrgGroupRecord.id.in_(clean_group_ids),
                    )
                    .all()
                }
                missing = [g for g in clean_group_ids if g not in existing_gids]
                if missing:
                    raise HTTPException(status_code=404, detail=f"Group(s) not found in organization: {', '.join(missing)}")

            raw_token = secrets.token_urlsafe(32)
            now = _utcnow_naive()
            inv = OrgInviteRecord(
                id=f"inv-{uuid.uuid4().hex[:12]}",
                org_id=org_id,
                email=target_email,
                base_role=target_role,
                group_ids_json=clean_group_ids,
                token_hash=_hash_invite_token(raw_token),
                status="pending",
                invited_by=caller_email,
                expires_at=now + timedelta(hours=int(payload.expiresInHours)),
                created_at=now,
            )
            session.add(inv)
            session.flush()
            return {
                "invite": _serialize_invite(inv, org),
                "token": raw_token,
            }

    return await asyncio.to_thread(_sync)


@router.delete("/api/orgs/{org_id}/invites/{invite_id}")
async def revoke_org_invite(org_id: str, invite_id: str, request: Request) -> Dict[str, Any]:
    caller_email = await resolve_caller_email(request, allow_default_email=False)
    db_mgr = get_db()

    def _sync() -> Dict[str, Any]:
        with db_mgr.session_scope() as session:
            caller_mem, _ = _require_org_membership(session, org_id, caller_email)
            eff = resolve_effective_permissions(org_id, caller_email, db=db_mgr, session=session)
            if caller_mem.base_role != "owner":
                require_platform_permission(eff, "members:manage")

            inv = (
                session.query(OrgInviteRecord)
                .filter(OrgInviteRecord.id == invite_id, OrgInviteRecord.org_id == org_id)
                .first()
            )
            if inv is None:
                raise HTTPException(status_code=404, detail="Invite not found.")
            if inv.status == "accepted":
                raise HTTPException(status_code=409, detail="Cannot revoke an already accepted invite.")

            inv.status = "revoked"
            session.flush()
            return {"status": "revoked", "id": invite_id}

    return await asyncio.to_thread(_sync)


# ---------------------------------------------------------------------------
# Groups Endpoints
# ---------------------------------------------------------------------------


@router.get("/api/orgs/{org_id}/groups")
async def list_org_groups(org_id: str, request: Request) -> Dict[str, Any]:
    caller_email = await resolve_caller_email(request, allow_default_email=False)
    db_mgr = get_db()

    def _sync() -> Dict[str, Any]:
        with db_mgr.session_scope() as session:
            _require_org_membership(session, org_id, caller_email)
            eff = resolve_effective_permissions(org_id, caller_email, db=db_mgr, session=session)
            require_platform_permission(eff, "groups:read")

            groups = (
                session.query(OrgGroupRecord)
                .filter(OrgGroupRecord.org_id == org_id)
                .order_by(OrgGroupRecord.name.asc(), OrgGroupRecord.id.asc())
                .all()
            )
            group_ids = [g.id for g in groups]
            members_by_group: Dict[str, List[str]] = {gid: [] for gid in group_ids}
            if group_ids:
                gm_rows = (
                    session.query(OrgGroupMemberRecord)
                    .filter(OrgGroupMemberRecord.group_id.in_(group_ids))
                    .all()
                )
                for gm in gm_rows:
                    members_by_group.setdefault(gm.group_id, []).append(gm.user_email)

            return {
                "groups": [_serialize_group(g, members_by_group.get(g.id, [])) for g in groups]
            }

    return await asyncio.to_thread(_sync)


@router.post("/api/orgs/{org_id}/groups", status_code=201)
async def create_org_group(org_id: str, payload: GroupCreateRequest, request: Request) -> Dict[str, Any]:
    caller_email = await resolve_caller_email(request, allow_default_email=False)
    clean_name = (payload.name or "").strip()
    if not clean_name:
        raise HTTPException(status_code=422, detail="Group name cannot be empty.")
    db_mgr = get_db()

    def _sync() -> Dict[str, Any]:
        with db_mgr.session_scope() as session:
            caller_mem, _ = _require_org_membership(session, org_id, caller_email)
            eff = resolve_effective_permissions(org_id, caller_email, db=db_mgr, session=session)
            if caller_mem.base_role != "owner":
                require_platform_permission(eff, "groups:manage")

            conflict = (
                session.query(OrgGroupRecord.id)
                .filter(OrgGroupRecord.org_id == org_id, OrgGroupRecord.name == clean_name)
                .first()
            )
            if conflict is not None:
                raise HTTPException(status_code=409, detail="Group name already exists in this organization.")

            grp = OrgGroupRecord(
                id=f"grp-{uuid.uuid4().hex[:10]}",
                org_id=org_id,
                name=clean_name,
                description=(payload.description or "").strip(),
            )
            session.add(grp)
            session.flush()

            clean_members = sorted({normalize_email(em) for em in payload.members if (em or "").strip()})
            for em in clean_members:
                session.add(OrgGroupMemberRecord(group_id=grp.id, user_email=em))
            session.flush()
            return _serialize_group(grp, clean_members)

    return await asyncio.to_thread(_sync)


@router.patch("/api/orgs/{org_id}/groups/{group_id}")
async def update_org_group(
    org_id: str,
    group_id: str,
    payload: GroupPatchRequest,
    request: Request,
) -> Dict[str, Any]:
    caller_email = await resolve_caller_email(request, allow_default_email=False)
    db_mgr = get_db()

    def _sync() -> Dict[str, Any]:
        with db_mgr.session_scope() as session:
            caller_mem, _ = _require_org_membership(session, org_id, caller_email)
            eff = resolve_effective_permissions(org_id, caller_email, db=db_mgr, session=session)
            if caller_mem.base_role != "owner":
                require_platform_permission(eff, "groups:manage")

            grp = (
                session.query(OrgGroupRecord)
                .filter(OrgGroupRecord.id == group_id, OrgGroupRecord.org_id == org_id)
                .first()
            )
            if grp is None:
                raise HTTPException(status_code=404, detail="Group not found.")

            if payload.name is not None:
                clean_name = payload.name.strip()
                if not clean_name:
                    raise HTTPException(status_code=422, detail="Group name cannot be empty.")
                conflict = (
                    session.query(OrgGroupRecord.id)
                    .filter(
                        OrgGroupRecord.org_id == org_id,
                        OrgGroupRecord.name == clean_name,
                        OrgGroupRecord.id != group_id,
                    )
                    .first()
                )
                if conflict is not None:
                    raise HTTPException(status_code=409, detail="Group name already exists in this organization.")
                grp.name = clean_name

            if payload.description is not None:
                grp.description = payload.description.strip()

            session.flush()
            members = [
                r.user_email
                for r in session.query(OrgGroupMemberRecord).filter(OrgGroupMemberRecord.group_id == group_id).all()
            ]
            return _serialize_group(grp, members)

    return await asyncio.to_thread(_sync)


@router.delete("/api/orgs/{org_id}/groups/{group_id}")
async def delete_org_group(org_id: str, group_id: str, request: Request) -> Dict[str, Any]:
    caller_email = await resolve_caller_email(request, allow_default_email=False)
    db_mgr = get_db()

    def _sync() -> Dict[str, Any]:
        with db_mgr.session_scope() as session:
            caller_mem, _ = _require_org_membership(session, org_id, caller_email)
            eff = resolve_effective_permissions(org_id, caller_email, db=db_mgr, session=session)
            if caller_mem.base_role != "owner":
                require_platform_permission(eff, "groups:manage")

            grp = (
                session.query(OrgGroupRecord)
                .filter(OrgGroupRecord.id == group_id, OrgGroupRecord.org_id == org_id)
                .first()
            )
            if grp is None:
                raise HTTPException(status_code=404, detail="Group not found.")

            session.query(OrgPolicyBindingRecord).filter(
                OrgPolicyBindingRecord.org_id == org_id,
                OrgPolicyBindingRecord.subject_type == "group",
                OrgPolicyBindingRecord.subject_id == group_id,
            ).delete(synchronize_session=False)
            session.query(OrgGroupMemberRecord).filter(
                OrgGroupMemberRecord.group_id == group_id
            ).delete(synchronize_session=False)
            session.delete(grp)
            session.flush()
            return {"status": "deleted", "id": group_id}

    return await asyncio.to_thread(_sync)


@router.put("/api/orgs/{org_id}/groups/{group_id}/members")
async def set_org_group_members(
    org_id: str,
    group_id: str,
    payload: GroupMembersPutRequest,
    request: Request,
) -> Dict[str, Any]:
    caller_email = await resolve_caller_email(request, allow_default_email=False)
    db_mgr = get_db()

    def _sync() -> Dict[str, Any]:
        with db_mgr.session_scope() as session:
            caller_mem, _ = _require_org_membership(session, org_id, caller_email)
            eff = resolve_effective_permissions(org_id, caller_email, db=db_mgr, session=session)
            if caller_mem.base_role != "owner":
                require_platform_permission(eff, "groups:manage")

            grp = (
                session.query(OrgGroupRecord)
                .filter(OrgGroupRecord.id == group_id, OrgGroupRecord.org_id == org_id)
                .first()
            )
            if grp is None:
                raise HTTPException(status_code=404, detail="Group not found.")

            clean_members = sorted({normalize_email(em) for em in payload.members if (em or "").strip()})
            session.query(OrgGroupMemberRecord).filter(
                OrgGroupMemberRecord.group_id == group_id
            ).delete(synchronize_session=False)
            for em in clean_members:
                session.add(OrgGroupMemberRecord(group_id=group_id, user_email=em))
            session.flush()
            return _serialize_group(grp, clean_members)

    return await asyncio.to_thread(_sync)


# ---------------------------------------------------------------------------
# Policies Endpoints
# ---------------------------------------------------------------------------


@router.get("/api/orgs/{org_id}/policies")
async def list_org_policies(org_id: str, request: Request) -> Dict[str, Any]:
    caller_email = await resolve_caller_email(request, allow_default_email=False)
    db_mgr = get_db()

    def _sync() -> Dict[str, Any]:
        with db_mgr.session_scope() as session:
            _require_org_membership(session, org_id, caller_email)
            eff = resolve_effective_permissions(org_id, caller_email, db=db_mgr, session=session)
            require_platform_permission(eff, "policies:read")

            policies = (
                session.query(OrgAccessPolicyRecord)
                .filter(OrgAccessPolicyRecord.org_id == org_id)
                .order_by(OrgAccessPolicyRecord.name.asc(), OrgAccessPolicyRecord.id.asc())
                .all()
            )
            return {"policies": [_serialize_policy(p) for p in policies]}

    return await asyncio.to_thread(_sync)


@router.post("/api/orgs/{org_id}/policies", status_code=201)
async def create_org_policy(org_id: str, payload: PolicyCreateRequest, request: Request) -> Dict[str, Any]:
    caller_email = await resolve_caller_email(request, allow_default_email=False)
    clean_name = (payload.name or "").strip()
    if not clean_name:
        raise HTTPException(status_code=422, detail="Policy name cannot be empty.")
    normalized_rules = _validate_policy_rules(payload.rules)
    db_mgr = get_db()

    def _sync() -> Dict[str, Any]:
        with db_mgr.session_scope() as session:
            caller_mem, _ = _require_org_membership(session, org_id, caller_email)
            eff = resolve_effective_permissions(org_id, caller_email, db=db_mgr, session=session)
            if caller_mem.base_role != "owner":
                require_platform_permission(eff, "policies:manage")

            conflict = (
                session.query(OrgAccessPolicyRecord.id)
                .filter(OrgAccessPolicyRecord.org_id == org_id, OrgAccessPolicyRecord.name == clean_name)
                .first()
            )
            if conflict is not None:
                raise HTTPException(status_code=409, detail="Policy name already exists in this organization.")

            pol = OrgAccessPolicyRecord(
                id=f"pol-{uuid.uuid4().hex[:10]}",
                org_id=org_id,
                name=clean_name,
                description=(payload.description or "").strip(),
                rules_json=normalized_rules,
            )
            session.add(pol)
            session.flush()
            return _serialize_policy(pol)

    return await asyncio.to_thread(_sync)


@router.patch("/api/orgs/{org_id}/policies/{policy_id}")
async def update_org_policy(
    org_id: str,
    policy_id: str,
    payload: PolicyPatchRequest,
    request: Request,
) -> Dict[str, Any]:
    caller_email = await resolve_caller_email(request, allow_default_email=False)
    normalized_rules = _validate_policy_rules(payload.rules) if payload.rules is not None else None
    db_mgr = get_db()

    def _sync() -> Dict[str, Any]:
        with db_mgr.session_scope() as session:
            caller_mem, _ = _require_org_membership(session, org_id, caller_email)
            eff = resolve_effective_permissions(org_id, caller_email, db=db_mgr, session=session)
            if caller_mem.base_role != "owner":
                require_platform_permission(eff, "policies:manage")

            pol = (
                session.query(OrgAccessPolicyRecord)
                .filter(OrgAccessPolicyRecord.id == policy_id, OrgAccessPolicyRecord.org_id == org_id)
                .first()
            )
            if pol is None:
                raise HTTPException(status_code=404, detail="Policy not found.")

            if payload.name is not None:
                clean_name = payload.name.strip()
                if not clean_name:
                    raise HTTPException(status_code=422, detail="Policy name cannot be empty.")
                conflict = (
                    session.query(OrgAccessPolicyRecord.id)
                    .filter(
                        OrgAccessPolicyRecord.org_id == org_id,
                        OrgAccessPolicyRecord.name == clean_name,
                        OrgAccessPolicyRecord.id != policy_id,
                    )
                    .first()
                )
                if conflict is not None:
                    raise HTTPException(status_code=409, detail="Policy name already exists in this organization.")
                pol.name = clean_name

            if payload.description is not None:
                pol.description = payload.description.strip()

            if normalized_rules is not None:
                pol.rules_json = normalized_rules

            pol.updated_at = _utcnow_naive()
            session.flush()
            return _serialize_policy(pol)

    return await asyncio.to_thread(_sync)


@router.delete("/api/orgs/{org_id}/policies/{policy_id}")
async def delete_org_policy(org_id: str, policy_id: str, request: Request) -> Dict[str, Any]:
    caller_email = await resolve_caller_email(request, allow_default_email=False)
    db_mgr = get_db()

    def _sync() -> Dict[str, Any]:
        with db_mgr.session_scope() as session:
            caller_mem, _ = _require_org_membership(session, org_id, caller_email)
            eff = resolve_effective_permissions(org_id, caller_email, db=db_mgr, session=session)
            if caller_mem.base_role != "owner":
                require_platform_permission(eff, "policies:manage")

            pol = (
                session.query(OrgAccessPolicyRecord)
                .filter(OrgAccessPolicyRecord.id == policy_id, OrgAccessPolicyRecord.org_id == org_id)
                .first()
            )
            if pol is None:
                raise HTTPException(status_code=404, detail="Policy not found.")

            session.query(OrgPolicyBindingRecord).filter(
                OrgPolicyBindingRecord.org_id == org_id,
                OrgPolicyBindingRecord.policy_id == policy_id,
            ).delete(synchronize_session=False)
            session.delete(pol)
            session.flush()
            return {"status": "deleted", "id": policy_id}

    return await asyncio.to_thread(_sync)


# ---------------------------------------------------------------------------
# Policy Bindings Endpoints
# ---------------------------------------------------------------------------


@router.get("/api/orgs/{org_id}/policy-bindings")
async def list_org_policy_bindings(org_id: str, request: Request) -> Dict[str, Any]:
    caller_email = await resolve_caller_email(request, allow_default_email=False)
    db_mgr = get_db()

    def _sync() -> Dict[str, Any]:
        with db_mgr.session_scope() as session:
            _require_org_membership(session, org_id, caller_email)
            eff = resolve_effective_permissions(org_id, caller_email, db=db_mgr, session=session)
            require_platform_permission(eff, "policies:read")

            rows = (
                session.query(OrgPolicyBindingRecord, OrgAccessPolicyRecord.name)
                .join(OrgAccessPolicyRecord, OrgPolicyBindingRecord.policy_id == OrgAccessPolicyRecord.id)
                .filter(OrgPolicyBindingRecord.org_id == org_id)
                .order_by(OrgPolicyBindingRecord.created_at.asc(), OrgPolicyBindingRecord.id.asc())
                .all()
            )
            return {
                "bindings": [_serialize_binding(b, pol_name) for b, pol_name in rows]
            }

    return await asyncio.to_thread(_sync)


@router.post("/api/orgs/{org_id}/policy-bindings", status_code=201)
async def create_org_policy_binding(
    org_id: str,
    payload: PolicyBindingCreateRequest,
    request: Request,
) -> Dict[str, Any]:
    caller_email = await resolve_caller_email(request, allow_default_email=False)
    subj_type = (payload.subjectType or "").strip().lower()
    if subj_type not in ("user", "group"):
        raise HTTPException(status_code=422, detail="subjectType must be 'user' or 'group'.")

    subj_id = normalize_email(payload.subjectId) if subj_type == "user" else payload.subjectId.strip()
    if not subj_id:
        raise HTTPException(status_code=422, detail="subjectId cannot be empty.")

    db_mgr = get_db()

    def _sync() -> Dict[str, Any]:
        with db_mgr.session_scope() as session:
            caller_mem, _ = _require_org_membership(session, org_id, caller_email)
            eff = resolve_effective_permissions(org_id, caller_email, db=db_mgr, session=session)
            if caller_mem.base_role != "owner":
                require_platform_permission(eff, "policies:manage")

            pol = (
                session.query(OrgAccessPolicyRecord)
                .filter(OrgAccessPolicyRecord.id == payload.policyId, OrgAccessPolicyRecord.org_id == org_id)
                .first()
            )
            if pol is None:
                raise HTTPException(status_code=404, detail="Policy not found in organization.")

            if subj_type == "group":
                grp = (
                    session.query(OrgGroupRecord)
                    .filter(OrgGroupRecord.id == subj_id, OrgGroupRecord.org_id == org_id)
                    .first()
                )
                if grp is None:
                    raise HTTPException(status_code=404, detail="Target group not found in organization.")

            conflict = (
                session.query(OrgPolicyBindingRecord.id)
                .filter(
                    OrgPolicyBindingRecord.org_id == org_id,
                    OrgPolicyBindingRecord.policy_id == pol.id,
                    OrgPolicyBindingRecord.subject_type == subj_type,
                    OrgPolicyBindingRecord.subject_id == subj_id,
                )
                .first()
            )
            if conflict is not None:
                raise HTTPException(status_code=409, detail="Policy binding already exists.")

            binding = OrgPolicyBindingRecord(
                id=f"bnd-{uuid.uuid4().hex[:10]}",
                org_id=org_id,
                policy_id=pol.id,
                subject_type=subj_type,
                subject_id=subj_id,
            )
            session.add(binding)
            session.flush()
            return _serialize_binding(binding, pol.name)

    return await asyncio.to_thread(_sync)


@router.delete("/api/orgs/{org_id}/policy-bindings/{binding_id}")
async def delete_org_policy_binding(org_id: str, binding_id: str, request: Request) -> Dict[str, Any]:
    caller_email = await resolve_caller_email(request, allow_default_email=False)
    db_mgr = get_db()

    def _sync() -> Dict[str, Any]:
        with db_mgr.session_scope() as session:
            caller_mem, _ = _require_org_membership(session, org_id, caller_email)
            eff = resolve_effective_permissions(org_id, caller_email, db=db_mgr, session=session)
            if caller_mem.base_role != "owner":
                require_platform_permission(eff, "policies:manage")

            binding = (
                session.query(OrgPolicyBindingRecord)
                .filter(
                    OrgPolicyBindingRecord.id == binding_id,
                    OrgPolicyBindingRecord.org_id == org_id,
                )
                .first()
            )
            if binding is None:
                raise HTTPException(status_code=404, detail="Policy binding not found.")

            session.delete(binding)
            session.flush()
            return {"status": "deleted", "id": binding_id}

    return await asyncio.to_thread(_sync)
