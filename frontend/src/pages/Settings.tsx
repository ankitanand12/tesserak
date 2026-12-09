import React, { useCallback, useEffect, useMemo, useState } from 'react';
import {
  Alert,
  Box,
  Button,
  Checkbox,
  Chip,
  CircularProgress,
  Dialog,
  DialogActions,
  DialogContent,
  DialogTitle,
  Divider,
  FormControl,
  FormControlLabel,
  Grid,
  IconButton,
  InputLabel,
  MenuItem,
  OutlinedInput,
  Select,
  Switch,
  Tab,
  Tabs,
  Table,
  TableBody,
  TableCell,
  TableContainer,
  TableHead,
  TableRow,
  TextField,
  Tooltip,
  Typography,
} from '@mui/material';
import {
  Add as AddIcon,
  AdminPanelSettings as AdminIcon,
  Business as BusinessIcon,
  CheckCircleOutline as AcceptIcon,
  CloudDownload as DownloadIcon,
  CloudUpload as UploadIcon,
  ContentCopy as CopyIcon,
  DeleteOutline as DeleteIcon,
  EditOutlined as EditIcon,
  GroupAdd as GroupAddIcon,
  Groups as GroupsIcon,
  Key as KeyIcon,
  Link as BindIcon,
  NotificationsActive as NotificationsIcon,
  PersonAdd as PersonAddIcon,
  Policy as PolicyIcon,
  Preview as PreviewIcon,
  Refresh as RefreshIcon,
  Security as SecurityIcon,
  Star as StarIcon,
  StarBorder as StarBorderIcon,
} from '@mui/icons-material';
import { ConfirmDeleteDialog } from '../components/ConfirmDeleteDialog';
import { Perspective3DCard } from '../components/Perspective3DCard';
import { useTesserakAuth } from '../auth/AuthContext';
import { apiUrl } from '../config/api';
import { invalidateSwrCache } from '../utils/swrCache';
import type {
  EffectivePermissionsSummary,
  OrgAccessPolicy,
  OrgBaseRole,
  OrgExportResult,
  OrgGroup,
  OrgImportResult,
  OrgInvite,
  OrgMember,
  OrgPolicyBinding,
  PendingInvite,
  PolicyRule,
} from '../types/user';

type SettingsTabKey = 'general' | 'members' | 'groups' | 'policies' | 'preview' | 'backup';

const SETTINGS_FLASH_KEY = 'tesserak_settings_flash';
const BASE_ROLES: OrgBaseRole[] = ['owner', 'admin', 'operator', 'viewer', 'custom'];
const K8S_ACTION_OPTIONS = ['view', 'logs', 'exec', 'create', 'edit', 'delete', 'admin'];
const K8S_RESOURCE_PRESETS = [
  '*',
  'pods',
  'pods/log',
  'pods/exec',
  'deployments',
  'services',
  'configmaps',
  'secrets',
  'events',
  'nodes',
];
const PLATFORM_SCOPE_PRESETS = [
  '*',
  'clusters:read',
  'clusters:write',
  'clusters:sync',
  'clusters:nodegroups',
  'clusters:addons',
  'resources:read',
  'resources:write',
  'pipelines:read',
  'pipelines:trigger',
  'guardrails:read',
  'integrations:read',
  'members:manage',
  'groups:manage',
  'policies:manage',
];

interface RuleDraft {
  effect: 'allow' | 'deny';
  clustersText: string;
  namespacesText: string;
  k8sResourcesText: string;
  actions: string[];
  platformScopesText: string;
}

const createEmptyRuleDraft = (overrides?: Partial<RuleDraft>): RuleDraft => ({
  effect: 'allow',
  clustersText: '*',
  namespacesText: '*',
  k8sResourcesText: 'pods',
  actions: ['view'],
  platformScopesText: '',
  ...overrides,
});

const parseCsvList = (raw: string, fallback: string[] = []): string[] => {
  const items = raw
    .split(',')
    .map((s) => s.trim())
    .filter(Boolean);
  return items.length > 0 ? Array.from(new Set(items)) : fallback;
};

const ruleToDraft = (rule: PolicyRule): RuleDraft => ({
  effect: rule.effect === 'deny' ? 'deny' : 'allow',
  clustersText: (rule.clusters && rule.clusters.length > 0 ? rule.clusters : ['*']).join(', '),
  namespacesText: (rule.namespaces && rule.namespaces.length > 0 ? rule.namespaces : ['*']).join(', '),
  k8sResourcesText: (rule.k8sResources && rule.k8sResources.length > 0 ? rule.k8sResources : ['*']).join(', '),
  actions: Array.isArray(rule.actions) && rule.actions.length > 0 ? rule.actions : ['view'],
  platformScopesText: (rule.platformScopes || []).join(', '),
});

const draftToRule = (draft: RuleDraft): PolicyRule => ({
  effect: draft.effect,
  clusters: parseCsvList(draft.clustersText, ['*']),
  namespaces: parseCsvList(draft.namespacesText, ['*']),
  k8sResources: parseCsvList(draft.k8sResourcesText, ['*']),
  actions: draft.actions.length > 0 ? draft.actions : ['view'],
  platformScopes: parseCsvList(draft.platformScopesText, []),
});

const normalizeRule = (r: any): PolicyRule => ({
  effect: r?.effect === 'deny' ? 'deny' : 'allow',
  clusters: Array.isArray(r?.clusters) ? r.clusters.map(String) : ['*'],
  namespaces: Array.isArray(r?.namespaces) ? r.namespaces.map(String) : ['*'],
  k8sResources: Array.isArray(r?.k8sResources ?? r?.k8s_resources)
    ? (r.k8sResources ?? r.k8s_resources).map(String)
    : ['*'],
  actions: Array.isArray(r?.actions) ? r.actions.map(String) : ['view'],
  platformScopes: Array.isArray(r?.platformScopes ?? r?.platform_scopes)
    ? (r.platformScopes ?? r.platform_scopes).map(String)
    : [],
});

const normalizeMembers = (raw: any): OrgMember[] => {
  const list = Array.isArray(raw) ? raw : Array.isArray(raw?.members) ? raw.members : [];
  return list
    .filter((m: any) => m && typeof (m.userEmail ?? m.user_email ?? m.email) === 'string')
    .map((m: any) => ({
      orgId: m.orgId ?? m.org_id,
      userEmail: String(m.userEmail ?? m.user_email ?? m.email),
      baseRole: String(m.baseRole ?? m.base_role ?? 'viewer'),
      joinedAt: m.joinedAt ?? m.joined_at,
      invitedBy: m.invitedBy ?? m.invited_by ?? null,
      groupIds: Array.isArray(m.groupIds ?? m.group_ids) ? (m.groupIds ?? m.group_ids).map(String) : [],
      groupNames: Array.isArray(m.groupNames ?? m.group_names) ? (m.groupNames ?? m.group_names).map(String) : [],
      groups: Array.isArray(m.groups) ? m.groups : [],
    }));
};

const normalizeInvites = (raw: any): OrgInvite[] => {
  const list = Array.isArray(raw) ? raw : Array.isArray(raw?.invites) ? raw.invites : [];
  return list
    .filter((i: any) => i && typeof i.id === 'string')
    .map((i: any) => ({
      id: String(i.id),
      orgId: String(i.orgId ?? i.org_id ?? ''),
      email: String(i.email ?? ''),
      baseRole: String(i.baseRole ?? i.base_role ?? 'operator'),
      groupIds: Array.isArray(i.groupIds ?? i.group_ids ?? i.group_ids_json)
        ? (i.groupIds ?? i.group_ids ?? i.group_ids_json).map(String)
        : [],
      status: String(i.status ?? 'pending'),
      invitedBy: i.invitedBy ?? i.invited_by ?? null,
      expiresAt: i.expiresAt ?? i.expires_at ?? null,
      createdAt: i.createdAt ?? i.created_at ?? null,
      token: typeof i.token === 'string' ? i.token : undefined,
      inviteUrl: typeof (i.inviteUrl ?? i.invite_url) === 'string' ? (i.inviteUrl ?? i.invite_url) : undefined,
    }));
};

const normalizePendingInvites = (raw: any): PendingInvite[] => {
  const list = Array.isArray(raw)
    ? raw
    : Array.isArray(raw?.invites)
    ? raw.invites
    : Array.isArray(raw?.pendingInvites)
    ? raw.pendingInvites
    : [];
  return list
    .filter((i: any) => i && typeof i.id === 'string')
    .map((i: any) => ({
      id: String(i.id),
      orgId: String(i.orgId ?? i.org_id ?? ''),
      orgName: typeof (i.orgName ?? i.org_name) === 'string' ? (i.orgName ?? i.org_name) : undefined,
      orgSlug: typeof (i.orgSlug ?? i.org_slug) === 'string' ? (i.orgSlug ?? i.org_slug) : undefined,
      email: String(i.email ?? ''),
      baseRole: String(i.baseRole ?? i.base_role ?? 'operator'),
      groupIds: Array.isArray(i.groupIds ?? i.group_ids) ? (i.groupIds ?? i.group_ids).map(String) : [],
      invitedBy: i.invitedBy ?? i.invited_by ?? null,
      expiresAt: i.expiresAt ?? i.expires_at ?? null,
      createdAt: i.createdAt ?? i.created_at ?? null,
      token: typeof i.token === 'string' ? i.token : undefined,
    }));
};

const normalizeGroups = (raw: any): OrgGroup[] => {
  const list = Array.isArray(raw) ? raw : Array.isArray(raw?.groups) ? raw.groups : [];
  return list
    .filter((g: any) => g && typeof g.id === 'string')
    .map((g: any) => ({
      id: String(g.id),
      orgId: String(g.orgId ?? g.org_id ?? ''),
      name: String(g.name ?? ''),
      description: String(g.description ?? ''),
      members: Array.isArray(g.members) ? g.members.map(String) : [],
      createdAt: g.createdAt ?? g.created_at ?? null,
    }));
};

const normalizePolicies = (raw: any): OrgAccessPolicy[] => {
  const list = Array.isArray(raw) ? raw : Array.isArray(raw?.policies) ? raw.policies : [];
  return list
    .filter((p: any) => p && typeof p.id === 'string')
    .map((p: any) => ({
      id: String(p.id),
      orgId: String(p.orgId ?? p.org_id ?? ''),
      name: String(p.name ?? ''),
      description: String(p.description ?? ''),
      rules: Array.isArray(p.rules ?? p.rules_json) ? (p.rules ?? p.rules_json).map(normalizeRule) : [],
      createdAt: p.createdAt ?? p.created_at ?? null,
      updatedAt: p.updatedAt ?? p.updated_at ?? null,
    }));
};

const normalizeBindings = (raw: any): OrgPolicyBinding[] => {
  const list = Array.isArray(raw)
    ? raw
    : Array.isArray(raw?.bindings)
    ? raw.bindings
    : Array.isArray(raw?.policyBindings)
    ? raw.policyBindings
    : [];
  return list
    .filter((b: any) => b && typeof b.id === 'string')
    .map((b: any) => ({
      id: String(b.id),
      orgId: String(b.orgId ?? b.org_id ?? ''),
      policyId: String(b.policyId ?? b.policy_id ?? ''),
      policyName: typeof (b.policyName ?? b.policy_name) === 'string' ? (b.policyName ?? b.policy_name) : undefined,
      subjectType: b.subjectType === 'group' || b.subject_type === 'group' ? 'group' : 'user',
      subjectId: String(b.subjectId ?? b.subject_id ?? ''),
      createdAt: b.createdAt ?? b.created_at ?? null,
    }));
};

const normalizePreview = (raw: any, fallbackOrgId: string, fallbackEmail: string): EffectivePermissionsSummary | null => {
  if (!raw || typeof raw !== 'object') return null;
  const payload = raw.effective && typeof raw.effective === 'object' ? raw.effective : raw;
  const hasFields =
    'baseRole' in payload ||
    'base_role' in payload ||
    'platformScopes' in payload ||
    'platform_scopes' in payload ||
    'policyFingerprint' in payload ||
    'policy_fingerprint' in payload;
  if (!hasFields) return null;

  return {
    orgId: String(payload.orgId ?? payload.org_id ?? fallbackOrgId),
    userEmail: String(payload.userEmail ?? payload.user_email ?? fallbackEmail),
    baseRole: String(payload.baseRole ?? payload.base_role ?? 'viewer'),
    groupIds: Array.isArray(payload.groupIds ?? payload.group_ids)
      ? (payload.groupIds ?? payload.group_ids).map(String)
      : undefined,
    groupNames: Array.isArray(payload.groupNames ?? payload.group_names)
      ? (payload.groupNames ?? payload.group_names).map(String)
      : undefined,
    groups: Array.isArray(payload.groups) ? payload.groups : [],
    platformScopes: Array.isArray(payload.platformScopes ?? payload.platform_scopes)
      ? (payload.platformScopes ?? payload.platform_scopes).map(String)
      : [],
    denyPlatformScopes: Array.isArray(payload.denyPlatformScopes ?? payload.deny_platform_scopes)
      ? (payload.denyPlatformScopes ?? payload.deny_platform_scopes).map(String)
      : [],
    allowRules: Array.isArray(payload.allowRules ?? payload.allow_rules)
      ? (payload.allowRules ?? payload.allow_rules).map(normalizeRule)
      : [],
    denyRules: Array.isArray(payload.denyRules ?? payload.deny_rules)
      ? (payload.denyRules ?? payload.deny_rules).map(normalizeRule)
      : [],
    policyFingerprint: String(payload.policyFingerprint ?? payload.policy_fingerprint ?? ''),
    isClusterAdmin: Boolean(payload.isClusterAdmin ?? payload.is_cluster_admin ?? false),
    clusterWide:
      typeof (payload.clusterWide ?? payload.cluster_wide ?? payload.compiledK8s?.clusterWide) === 'boolean'
        ? Boolean(payload.clusterWide ?? payload.cluster_wide ?? payload.compiledK8s?.clusterWide)
        : undefined,
    allowedNamespaces: Array.isArray(payload.allowedNamespaces ?? payload.allowed_namespaces)
      ? (payload.allowedNamespaces ?? payload.allowed_namespaces).map(String)
      : undefined,
    deniedNamespaces: Array.isArray(payload.deniedNamespaces ?? payload.denied_namespaces)
      ? (payload.deniedNamespaces ?? payload.denied_namespaces).map(String)
      : undefined,
    compiledK8s: payload.compiledK8s && typeof payload.compiledK8s === 'object' ? payload.compiledK8s : undefined,
  };
};

const extractErrorMessage = (body: any, fallback: string): string => {
  if (!body) return fallback;
  if (typeof body.detail === 'string' && body.detail.trim()) return body.detail;
  if (typeof body.detail?.message === 'string' && body.detail.message.trim()) return body.detail.message;
  if (typeof body.message === 'string' && body.message.trim()) return body.message;
  return fallback;
};

const consumeSettingsFlash = (): {
  tab?: SettingsTabKey;
  importFeedback?: { type: 'success' | 'error'; text: string };
} | null => {
  try {
    const raw = sessionStorage.getItem(SETTINGS_FLASH_KEY);
    if (!raw) return null;
    sessionStorage.removeItem(SETTINGS_FLASH_KEY);
    return JSON.parse(raw);
  } catch {
    return null;
  }
};

type RbacConfirmAction =
  | { kind: 'member'; email: string }
  | { kind: 'invite'; invite: OrgInvite }
  | { kind: 'group'; group: OrgGroup }
  | { kind: 'policy'; policy: OrgAccessPolicy }
  | { kind: 'binding'; binding: OrgPolicyBinding; label: string };

export const Settings: React.FC = () => {
  const {
    isAuth0Configured,
    sessionUser,
    userEmail,
    orgs,
    activeOrg,
    orgsError,
    refreshOrgs,
    switchOrg,
    createOrg,
    setDefaultOrg,
    canPlatform,
    refreshAccess,
  } = useTesserakAuth();

  const [initialFlash] = useState(() => consumeSettingsFlash());
  const [activeTab, setActiveTab] = useState<SettingsTabKey>(initialFlash?.tab || 'general');
  const [backendAuthStatus, setBackendAuthStatus] = useState<{
    mode: string;
    auth0Configured: boolean;
    domainConfigured?: boolean;
    audienceConfigured?: boolean;
    devHeaderAuthEnabled?: boolean;
    database?: string;
  } | null>(null);
  const [authStatusError, setAuthStatusError] = useState(false);
  const [autoReconcile, setAutoReconcile] = useState(true);
  const [finopsAlerts, setFinopsAlerts] = useState(true);
  const [ephemeralReap, setEphemeralReap] = useState(true);

  // Shared RBAC data across tabs
  const [members, setMembers] = useState<OrgMember[]>([]);
  const [orgInvites, setOrgInvites] = useState<OrgInvite[]>([]);
  const [pendingInvites, setPendingInvites] = useState<PendingInvite[]>([]);
  const [groups, setGroups] = useState<OrgGroup[]>([]);
  const [policies, setPolicies] = useState<OrgAccessPolicy[]>([]);
  const [bindings, setBindings] = useState<OrgPolicyBinding[]>([]);

  // Members & Invites tab state
  const [membersFeedback, setMembersFeedback] = useState<{ type: 'success' | 'error'; text: string } | null>(null);
  const [inviteEmail, setInviteEmail] = useState('');
  const [inviteRole, setInviteRole] = useState<OrgBaseRole>('operator');
  const [inviteGroupIds, setInviteGroupIds] = useState<string[]>([]);
  const [sendingInvite, setSendingInvite] = useState(false);
  const [latestInviteToken, setLatestInviteToken] = useState<{ email: string; token: string } | null>(null);
  const [acceptingInviteId, setAcceptingInviteId] = useState<string | null>(null);
  const [updatingMemberEmail, setUpdatingMemberEmail] = useState<string | null>(null);
  const [createOrgOpen, setCreateOrgOpen] = useState(false);
  const [newOrgName, setNewOrgName] = useState('');
  const [newOrgSlug, setNewOrgSlug] = useState('');
  const [creatingOrg, setCreatingOrg] = useState(false);
  const [createOrgError, setCreateOrgError] = useState<string | null>(null);

  // Groups tab state
  const [groupsFeedback, setGroupsFeedback] = useState<{ type: 'success' | 'error'; text: string } | null>(null);
  const [editingGroupId, setEditingGroupId] = useState<string | null>(null);
  const [groupName, setGroupName] = useState('');
  const [groupDescription, setGroupDescription] = useState('');
  const [savingGroup, setSavingGroup] = useState(false);
  const [managingGroupId, setManagingGroupId] = useState<string | null>(null);
  const [groupMemberDraft, setGroupMemberDraft] = useState<string[]>([]);
  const [customGroupMemberEmail, setCustomGroupMemberEmail] = useState('');
  const [savingGroupMembers, setSavingGroupMembers] = useState(false);

  // Custom Policies tab state
  const [policiesFeedback, setPoliciesFeedback] = useState<{ type: 'success' | 'error'; text: string } | null>(null);
  const [editingPolicyId, setEditingPolicyId] = useState<string | null>(null);
  const [policyName, setPolicyName] = useState('');
  const [policyDescription, setPolicyDescription] = useState('');
  const [ruleDrafts, setRuleDrafts] = useState<RuleDraft[]>([createEmptyRuleDraft()]);
  const [savingPolicy, setSavingPolicy] = useState(false);

  // Policy Binding form state
  const [bindingPolicyId, setBindingPolicyId] = useState('');
  const [bindingSubjectType, setBindingSubjectType] = useState<'user' | 'group'>('user');
  const [bindingSubjectId, setBindingSubjectId] = useState('');
  const [savingBinding, setSavingBinding] = useState(false);

  // Effective Access Preview tab state
  const [previewUserEmail, setPreviewUserEmail] = useState<string>(userEmail || '');
  const [previewData, setPreviewData] = useState<EffectivePermissionsSummary | null>(null);
  const [previewLoading, setPreviewLoading] = useState(false);
  const [previewError, setPreviewError] = useState<string | null>(null);

  // RBAC confirm delete dialog state
  const [rbacConfirm, setRbacConfirm] = useState<RbacConfirmAction | null>(null);
  const [rbacDeleting, setRbacDeleting] = useState(false);

  // Workspace details & delete state
  const [workspaceName, setWorkspaceName] = useState(activeOrg?.name || '');
  const [workspaceSlug, setWorkspaceSlug] = useState(activeOrg?.slug || '');
  const [savingWorkspace, setSavingWorkspace] = useState(false);
  const [settingDefault, setSettingDefault] = useState(false);
  const [workspaceMsg, setWorkspaceMsg] = useState<{ type: 'success' | 'error'; text: string } | null>(null);
  const [deleteDialogOpen, setDeleteDialogOpen] = useState(false);
  const [deletingWorkspace, setDeletingWorkspace] = useState(false);

  // Export state
  const [includeSecrets, setIncludeSecrets] = useState(false);
  const [exportPassphrase, setExportPassphrase] = useState('');
  const [exporting, setExporting] = useState(false);
  const [exportFeedback, setExportFeedback] = useState<{ type: 'success' | 'error'; text: string } | null>(null);

  // Import state
  const [importJsonText, setImportJsonText] = useState('');
  const [importFileName, setImportFileName] = useState('');
  const [importPassphrase, setImportPassphrase] = useState('');
  const [importTargetName, setImportTargetName] = useState('');
  const [importTargetSlug, setImportTargetSlug] = useState('');
  const [importing, setImporting] = useState(false);
  const [importFeedback, setImportFeedback] = useState<{ type: 'success' | 'error'; text: string } | null>(
    initialFlash?.importFeedback || null
  );

  const canManageWorkspace = Boolean(
    activeOrg && (activeOrg.baseRole === 'owner' || activeOrg.baseRole === 'admin')
  );
  const isPersonalWorkspace = Boolean(activeOrg?.isPersonal);
  const isWorkspaceOwner = activeOrg?.baseRole === 'owner';
  const canManageMembers = Boolean(canManageWorkspace || canPlatform('members:manage'));
  const canManageGroups = Boolean(canManageWorkspace || canPlatform('groups:manage'));
  const canManagePolicies = Boolean(canManageWorkspace || canPlatform('policies:manage'));

  useEffect(() => {
    setWorkspaceName(activeOrg?.name || '');
    setWorkspaceSlug(activeOrg?.slug || '');
    setWorkspaceMsg(null);
  }, [activeOrg?.id, activeOrg?.name, activeOrg?.slug]);

  useEffect(() => {
    let active = true;
    fetch(apiUrl('/api/auth/status'))
      .then((r) => {
        if (!r.ok) throw new Error('Backend auth status unavailable');
        return r.json();
      })
      .then((data) => {
        if (!active) return;
        setBackendAuthStatus(data);
        setAuthStatusError(false);
      })
      .catch(() => {
        if (!active) return;
        setBackendAuthStatus(null);
        setAuthStatusError(true);
      });
    return () => {
      active = false;
    };
  }, []);

  const loadPendingIncomingInvites = useCallback(async () => {
    try {
      const res = await fetch(apiUrl('/api/orgs/invites/pending'));
      if (!res.ok) return;
      const body = await res.json().catch(() => ({}));
      const next = normalizePendingInvites(body);
      setPendingInvites((prev) => (next.length === 0 && prev.length === 0 ? prev : next));
    } catch {
      // Non-fatal in mock/offline environments
    }
  }, []);

  const loadMembersAndInvites = useCallback(async () => {
    if (!activeOrg?.id) return;
    const orgId = encodeURIComponent(activeOrg.id);
    const [memRes, invRes, grpRes] = await Promise.all([
      fetch(apiUrl(`/api/orgs/${orgId}/members`)).catch(() => null),
      canManageMembers ? fetch(apiUrl(`/api/orgs/${orgId}/invites`)).catch(() => null) : Promise.resolve(null),
      fetch(apiUrl(`/api/orgs/${orgId}/groups`)).catch(() => null),
    ]);
    if (memRes && memRes.ok) {
      const data = await memRes.json().catch(() => ({}));
      setMembers(normalizeMembers(data));
    }
    if (invRes && invRes.ok) {
      const data = await invRes.json().catch(() => ({}));
      setOrgInvites(normalizeInvites(data));
    }
    if (grpRes && grpRes.ok) {
      const data = await grpRes.json().catch(() => ({}));
      setGroups(normalizeGroups(data));
    }
    await loadPendingIncomingInvites();
  }, [activeOrg?.id, canManageMembers, loadPendingIncomingInvites]);

  const loadGroups = useCallback(async () => {
    if (!activeOrg?.id) return;
    const orgId = encodeURIComponent(activeOrg.id);
    const [grpRes, memRes] = await Promise.all([
      fetch(apiUrl(`/api/orgs/${orgId}/groups`)).catch(() => null),
      fetch(apiUrl(`/api/orgs/${orgId}/members`)).catch(() => null),
    ]);
    if (grpRes && grpRes.ok) {
      const data = await grpRes.json().catch(() => ({}));
      setGroups(normalizeGroups(data));
    }
    if (memRes && memRes.ok) {
      const data = await memRes.json().catch(() => ({}));
      setMembers(normalizeMembers(data));
    }
  }, [activeOrg?.id]);

  const loadPoliciesAndBindings = useCallback(async () => {
    if (!activeOrg?.id) return;
    const orgId = encodeURIComponent(activeOrg.id);
    const [polRes, bindRes, memRes, grpRes] = await Promise.all([
      fetch(apiUrl(`/api/orgs/${orgId}/policies`)).catch(() => null),
      fetch(apiUrl(`/api/orgs/${orgId}/policy-bindings`)).catch(() => null),
      fetch(apiUrl(`/api/orgs/${orgId}/members`)).catch(() => null),
      fetch(apiUrl(`/api/orgs/${orgId}/groups`)).catch(() => null),
    ]);
    if (polRes && polRes.ok) {
      const data = await polRes.json().catch(() => ({}));
      setPolicies(normalizePolicies(data));
    }
    if (bindRes && bindRes.ok) {
      const data = await bindRes.json().catch(() => ({}));
      setBindings(normalizeBindings(data));
    }
    if (memRes && memRes.ok) {
      const data = await memRes.json().catch(() => ({}));
      setMembers(normalizeMembers(data));
    }
    if (grpRes && grpRes.ok) {
      const data = await grpRes.json().catch(() => ({}));
      setGroups(normalizeGroups(data));
    }
  }, [activeOrg?.id]);

  const loadPreview = useCallback(
    async (targetEmail?: string) => {
      if (!activeOrg?.id) return;
      const resolvedEmail = (targetEmail || previewUserEmail || userEmail || '').trim();
      if (!resolvedEmail) return;
      setPreviewLoading(true);
      setPreviewError(null);
      try {
        const res = await fetch(
          apiUrl(
            `/api/orgs/${encodeURIComponent(activeOrg.id)}/access/preview?userEmail=${encodeURIComponent(
              resolvedEmail
            )}`
          )
        );
        const body = await res.json().catch(() => ({}));
        if (!res.ok) {
          throw new Error(extractErrorMessage(body, 'Failed to load effective access preview'));
        }
        setPreviewData(normalizePreview(body, activeOrg.id, resolvedEmail));
      } catch (err) {
        setPreviewData(null);
        setPreviewError(
          err instanceof Error ? err.message : 'Failed to load effective access preview'
        );
      } finally {
        setPreviewLoading(false);
      }
    },
    [activeOrg?.id, previewUserEmail, userEmail]
  );

  useEffect(() => {
    void loadPendingIncomingInvites();
  }, [loadPendingIncomingInvites, activeOrg?.id]);

  useEffect(() => {
    if (!activeOrg?.id) return;
    if (activeTab === 'members') {
      void loadMembersAndInvites();
    } else if (activeTab === 'groups') {
      void loadGroups();
    } else if (activeTab === 'policies') {
      void loadPoliciesAndBindings();
    } else if (activeTab === 'preview') {
      void loadMembersAndInvites();
      void loadPreview();
    }
  }, [activeTab, activeOrg?.id, loadMembersAndInvites, loadGroups, loadPoliciesAndBindings, loadPreview]);

  useEffect(() => {
    if (!previewUserEmail) {
      if (userEmail) {
        setPreviewUserEmail(userEmail);
      } else if (members.length > 0) {
        setPreviewUserEmail(members[0].userEmail);
      }
    }
  }, [userEmail, members, previewUserEmail]);

  const groupNameMap = useMemo(() => {
    const map = new Map<string, string>();
    groups.forEach((g) => map.set(g.id, g.name));
    return map;
  }, [groups]);

  const policyNameMap = useMemo(() => {
    const map = new Map<string, string>();
    policies.forEach((p) => map.set(p.id, p.name));
    return map;
  }, [policies]);

  // Members & Invites handlers
  const handleCreateOrgSubmit = async (e: React.FormEvent) => {
    e.preventDefault();
    if (!newOrgName.trim()) {
      setCreateOrgError('Organization name is required.');
      return;
    }
    setCreatingOrg(true);
    setCreateOrgError(null);
    try {
      const created = await createOrg({
        name: newOrgName.trim(),
        slug: newOrgSlug.trim() || undefined,
        accountType: 'organization',
      });
      setCreateOrgOpen(false);
      setNewOrgName('');
      setNewOrgSlug('');
      setMembersFeedback({
        type: 'success',
        text: `Created organization workspace "${created.name}". You can now invite teammates.`,
      });
    } catch (err) {
      setCreateOrgError(err instanceof Error ? err.message : 'Failed to create organization');
    } finally {
      setCreatingOrg(false);
    }
  };

  const handleSendInvite = async (e: React.FormEvent) => {
    e.preventDefault();
    if (!activeOrg?.id || isPersonalWorkspace || !inviteEmail.trim()) return;
    setSendingInvite(true);
    setMembersFeedback(null);
    try {
      const res = await fetch(
        apiUrl(`/api/orgs/${encodeURIComponent(activeOrg.id)}/invites`),
        {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({
            email: inviteEmail.trim().toLowerCase(),
            baseRole: inviteRole,
            groupIds: inviteGroupIds,
            expiresInHours: 168,
          }),
        }
      );
      const body = await res.json().catch(() => ({}));
      if (!res.ok) {
        throw new Error(extractErrorMessage(body, 'Failed to create invite'));
      }
      const createdToken = typeof (body?.token ?? body?.invite?.token) === 'string'
        ? String(body?.token ?? body?.invite?.token)
        : '';
      const createdEmail = String(body?.invite?.email || body?.email || inviteEmail.trim().toLowerCase());
      setInviteEmail('');
      setInviteRole('operator');
      setInviteGroupIds([]);
      setLatestInviteToken(createdToken ? { email: createdEmail, token: createdToken } : null);
      setMembersFeedback({
        type: 'success',
        text: `Invite sent to ${createdEmail}${createdToken ? ' (plaintext token ready to copy below)' : ''}.`,
      });
      await loadMembersAndInvites();
    } catch (err) {
      setMembersFeedback({
        type: 'error',
        text: err instanceof Error ? err.message : 'Failed to create invite',
      });
    } finally {
      setSendingInvite(false);
    }
  };

  const handleUpdateMemberRole = async (memberEmail: string, newRole: OrgBaseRole) => {
    if (!activeOrg?.id) return;
    setUpdatingMemberEmail(memberEmail);
    setMembersFeedback(null);
    try {
      const res = await fetch(
        apiUrl(
          `/api/orgs/${encodeURIComponent(activeOrg.id)}/members/${encodeURIComponent(memberEmail)}`
        ),
        {
          method: 'PATCH',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ baseRole: newRole }),
        }
      );
      const body = await res.json().catch(() => ({}));
      if (!res.ok) {
        throw new Error(extractErrorMessage(body, 'Failed to update member role'));
      }
      setMembersFeedback({
        type: 'success',
        text: `Updated ${memberEmail} role to ${newRole}.`,
      });
      await loadMembersAndInvites();
      if (userEmail && memberEmail.toLowerCase() === userEmail.toLowerCase()) {
        await refreshOrgs();
        await refreshAccess();
      }
    } catch (err) {
      setMembersFeedback({
        type: 'error',
        text: err instanceof Error ? err.message : 'Failed to update member role',
      });
    } finally {
      setUpdatingMemberEmail(null);
    }
  };

  const handleAcceptPendingInvite = async (invite: PendingInvite) => {
    setAcceptingInviteId(invite.id);
    setMembersFeedback(null);
    try {
      const res = await fetch(apiUrl('/api/orgs/invites/accept'), {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({
          ...(invite.token ? { token: invite.token } : {}),
          inviteId: invite.id,
        }),
      });
      const body = await res.json().catch(() => ({}));
      if (!res.ok) {
        throw new Error(extractErrorMessage(body, 'Failed to accept organization invite'));
      }
      await refreshOrgs();
      await refreshAccess();
      await loadMembersAndInvites();
      setMembersFeedback({
        type: 'success',
        text: `Joined ${invite.orgName || invite.orgId} as ${invite.baseRole}.`,
      });
    } catch (err) {
      setMembersFeedback({
        type: 'error',
        text: err instanceof Error ? err.message : 'Failed to accept organization invite',
      });
    } finally {
      setAcceptingInviteId(null);
    }
  };

  const handleCopyInviteToken = async (invite: OrgInvite) => {
    const valueToCopy = invite.token || invite.inviteUrl || invite.id;
    try {
      if (navigator.clipboard && typeof navigator.clipboard.writeText === 'function') {
        await navigator.clipboard.writeText(valueToCopy);
      }
      setMembersFeedback({
        type: 'success',
        text: `Copied invite token for ${invite.email} to clipboard.`,
      });
    } catch {
      setMembersFeedback({
        type: 'error',
        text: 'Clipboard access unavailable in this browser.',
      });
    }
  };

  // Groups handlers
  const handleSaveGroup = async (e: React.FormEvent) => {
    e.preventDefault();
    if (!activeOrg?.id || !groupName.trim()) return;
    setSavingGroup(true);
    setGroupsFeedback(null);
    try {
      const isEdit = Boolean(editingGroupId);
      const endpoint = isEdit
        ? `/api/orgs/${encodeURIComponent(activeOrg.id)}/groups/${encodeURIComponent(editingGroupId!)}`
        : `/api/orgs/${encodeURIComponent(activeOrg.id)}/groups`;
      const res = await fetch(apiUrl(endpoint), {
        method: isEdit ? 'PATCH' : 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({
          name: groupName.trim(),
          description: groupDescription.trim(),
        }),
      });
      const body = await res.json().catch(() => ({}));
      if (!res.ok) {
        throw new Error(extractErrorMessage(body, 'Failed to save group'));
      }
      setGroupsFeedback({
        type: 'success',
        text: isEdit ? `Updated group "${groupName.trim()}".` : `Created group "${groupName.trim()}".`,
      });
      setEditingGroupId(null);
      setGroupName('');
      setGroupDescription('');
      await loadGroups();
    } catch (err) {
      setGroupsFeedback({
        type: 'error',
        text: err instanceof Error ? err.message : 'Failed to save group',
      });
    } finally {
      setSavingGroup(false);
    }
  };

  const handleOpenGroupMembers = (group: OrgGroup) => {
    setManagingGroupId(group.id);
    setGroupMemberDraft(group.members || []);
    setCustomGroupMemberEmail('');
  };

  const handleSaveGroupMembers = async () => {
    if (!activeOrg?.id || !managingGroupId) return;
    setSavingGroupMembers(true);
    setGroupsFeedback(null);
    try {
      const cleaned = Array.from(
        new Set(groupMemberDraft.map((m) => m.trim().toLowerCase()).filter(Boolean))
      );
      const res = await fetch(
        apiUrl(
          `/api/orgs/${encodeURIComponent(activeOrg.id)}/groups/${encodeURIComponent(
            managingGroupId
          )}/members`
        ),
        {
          method: 'PUT',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ members: cleaned }),
        }
      );
      const body = await res.json().catch(() => ({}));
      if (!res.ok) {
        throw new Error(extractErrorMessage(body, 'Failed to update group members'));
      }
      setGroupsFeedback({ type: 'success', text: 'Group membership updated.' });
      setManagingGroupId(null);
      await loadGroups();
      await refreshAccess();
    } catch (err) {
      setGroupsFeedback({
        type: 'error',
        text: err instanceof Error ? err.message : 'Failed to update group members',
      });
    } finally {
      setSavingGroupMembers(false);
    }
  };

  // Custom Policies handlers
  const handleAddRuleDraft = () => {
    setRuleDrafts((prev) => [...prev, createEmptyRuleDraft()]);
  };

  const handleUpdateRuleDraft = (index: number, patch: Partial<RuleDraft>) => {
    setRuleDrafts((prev) => prev.map((r, idx) => (idx === index ? { ...r, ...patch } : r)));
  };

  const handleRemoveRuleDraft = (index: number) => {
    setRuleDrafts((prev) => (prev.length <= 1 ? prev : prev.filter((_, idx) => idx !== index)));
  };

  const handleToggleRuleAction = (index: number, action: string) => {
    setRuleDrafts((prev) =>
      prev.map((r, idx) => {
        if (idx !== index) return r;
        const exists = r.actions.includes(action);
        const nextActions = exists
          ? r.actions.filter((a) => a !== action)
          : [...r.actions, action];
        return { ...r, actions: nextActions };
      })
    );
  };

  const handleApplyPodOnlyPreset = () => {
    setRuleDrafts([
      createEmptyRuleDraft({
        effect: 'allow',
        clustersText: '*',
        namespacesText: 'payments',
        k8sResourcesText: 'pods, pods/log, pods/exec',
        actions: ['view', 'logs', 'exec'],
        platformScopesText: 'clusters:read',
      }),
    ]);
    if (!policyName.trim()) {
      setPolicyName('namespace-pods-only');
    }
  };

  const handleApplyDenySecretsPreset = () => {
    setRuleDrafts((prev) => [
      ...prev,
      createEmptyRuleDraft({
        effect: 'deny',
        clustersText: '*',
        namespacesText: '*',
        k8sResourcesText: 'secrets',
        actions: ['view', 'create', 'edit', 'delete'],
        platformScopesText: '',
      }),
    ]);
  };

  const handleSavePolicy = async (e: React.FormEvent) => {
    e.preventDefault();
    if (!activeOrg?.id || !policyName.trim()) return;
    setSavingPolicy(true);
    setPoliciesFeedback(null);
    try {
      const isEdit = Boolean(editingPolicyId);
      const endpoint = isEdit
        ? `/api/orgs/${encodeURIComponent(activeOrg.id)}/policies/${encodeURIComponent(editingPolicyId!)}`
        : `/api/orgs/${encodeURIComponent(activeOrg.id)}/policies`;
      const res = await fetch(apiUrl(endpoint), {
        method: isEdit ? 'PATCH' : 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({
          name: policyName.trim(),
          description: policyDescription.trim(),
          rules: ruleDrafts.map(draftToRule),
        }),
      });
      const body = await res.json().catch(() => ({}));
      if (!res.ok) {
        throw new Error(extractErrorMessage(body, 'Failed to save access policy'));
      }
      setPoliciesFeedback({
        type: 'success',
        text: isEdit ? `Updated policy "${policyName.trim()}".` : `Created policy "${policyName.trim()}".`,
      });
      setEditingPolicyId(null);
      setPolicyName('');
      setPolicyDescription('');
      setRuleDrafts([createEmptyRuleDraft()]);
      await loadPoliciesAndBindings();
      await refreshAccess();
    } catch (err) {
      setPoliciesFeedback({
        type: 'error',
        text: err instanceof Error ? err.message : 'Failed to save access policy',
      });
    } finally {
      setSavingPolicy(false);
    }
  };

  const handleEditPolicy = (policy: OrgAccessPolicy) => {
    setEditingPolicyId(policy.id);
    setPolicyName(policy.name);
    setPolicyDescription(policy.description || '');
    setRuleDrafts(
      policy.rules.length > 0 ? policy.rules.map(ruleToDraft) : [createEmptyRuleDraft()]
    );
  };

  const handleCreateBinding = async (e: React.FormEvent) => {
    e.preventDefault();
    if (!activeOrg?.id || !bindingPolicyId || !bindingSubjectId) return;
    setSavingBinding(true);
    setPoliciesFeedback(null);
    try {
      const res = await fetch(
        apiUrl(`/api/orgs/${encodeURIComponent(activeOrg.id)}/policy-bindings`),
        {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({
            policyId: bindingPolicyId,
            subjectType: bindingSubjectType,
            subjectId: bindingSubjectId,
          }),
        }
      );
      const body = await res.json().catch(() => ({}));
      if (!res.ok) {
        throw new Error(extractErrorMessage(body, 'Failed to bind policy'));
      }
      setPoliciesFeedback({ type: 'success', text: 'Policy binding created.' });
      setBindingSubjectId('');
      await loadPoliciesAndBindings();
      await refreshAccess();
    } catch (err) {
      setPoliciesFeedback({
        type: 'error',
        text: err instanceof Error ? err.message : 'Failed to bind policy',
      });
    } finally {
      setSavingBinding(false);
    }
  };

  // Unified destructive RBAC confirm handler (ConfirmDeleteDialog)
  const handleConfirmRbacDelete = async () => {
    if (!activeOrg?.id || !rbacConfirm) return;
    const orgId = encodeURIComponent(activeOrg.id);
    setRbacDeleting(true);
    try {
      if (rbacConfirm.kind === 'member') {
        const res = await fetch(
          apiUrl(`/api/orgs/${orgId}/members/${encodeURIComponent(rbacConfirm.email)}`),
          { method: 'DELETE' }
        );
        const body = await res.json().catch(() => ({}));
        if (!res.ok) throw new Error(extractErrorMessage(body, 'Failed to remove member'));
        if (bindingSubjectType === 'user' && bindingSubjectId === rbacConfirm.email) {
          setBindingSubjectId('');
        }
        setMembersFeedback({ type: 'success', text: `Removed ${rbacConfirm.email} from organization.` });
        await loadMembersAndInvites();
      } else if (rbacConfirm.kind === 'invite') {
        const res = await fetch(
          apiUrl(`/api/orgs/${orgId}/invites/${encodeURIComponent(rbacConfirm.invite.id)}`),
          { method: 'DELETE' }
        );
        const body = await res.json().catch(() => ({}));
        if (!res.ok) throw new Error(extractErrorMessage(body, 'Failed to revoke invite'));
        setMembersFeedback({ type: 'success', text: `Revoked invite for ${rbacConfirm.invite.email}.` });
        await loadMembersAndInvites();
      } else if (rbacConfirm.kind === 'group') {
        const res = await fetch(
          apiUrl(`/api/orgs/${orgId}/groups/${encodeURIComponent(rbacConfirm.group.id)}`),
          { method: 'DELETE' }
        );
        const body = await res.json().catch(() => ({}));
        if (!res.ok) throw new Error(extractErrorMessage(body, 'Failed to delete group'));
        if (editingGroupId === rbacConfirm.group.id) {
          setEditingGroupId(null);
          setGroupName('');
          setGroupDescription('');
        }
        if (managingGroupId === rbacConfirm.group.id) {
          setManagingGroupId(null);
        }
        if (bindingSubjectType === 'group' && bindingSubjectId === rbacConfirm.group.id) {
          setBindingSubjectId('');
        }
        setGroupsFeedback({ type: 'success', text: `Deleted group "${rbacConfirm.group.name}".` });
        await loadGroups();
        await refreshAccess();
      } else if (rbacConfirm.kind === 'policy') {
        const res = await fetch(
          apiUrl(`/api/orgs/${orgId}/policies/${encodeURIComponent(rbacConfirm.policy.id)}`),
          { method: 'DELETE' }
        );
        const body = await res.json().catch(() => ({}));
        if (!res.ok) throw new Error(extractErrorMessage(body, 'Failed to delete policy'));
        if (bindingPolicyId === rbacConfirm.policy.id) {
          setBindingPolicyId('');
        }
        if (editingPolicyId === rbacConfirm.policy.id) {
          setEditingPolicyId(null);
          setPolicyName('');
          setPolicyDescription('');
          setRuleDrafts([createEmptyRuleDraft()]);
        }
        setPoliciesFeedback({ type: 'success', text: `Deleted policy "${rbacConfirm.policy.name}".` });
        await loadPoliciesAndBindings();
        await refreshAccess();
      } else if (rbacConfirm.kind === 'binding') {
        const res = await fetch(
          apiUrl(`/api/orgs/${orgId}/policy-bindings/${encodeURIComponent(rbacConfirm.binding.id)}`),
          { method: 'DELETE' }
        );
        const body = await res.json().catch(() => ({}));
        if (!res.ok) throw new Error(extractErrorMessage(body, 'Failed to remove policy binding'));
        setPoliciesFeedback({ type: 'success', text: 'Policy binding removed.' });
        await loadPoliciesAndBindings();
        await refreshAccess();
      }
      setRbacConfirm(null);
    } catch (err) {
      const message = err instanceof Error ? err.message : 'Action failed';
      if (rbacConfirm.kind === 'member' || rbacConfirm.kind === 'invite') {
        setMembersFeedback({ type: 'error', text: message });
      } else if (rbacConfirm.kind === 'group') {
        setGroupsFeedback({ type: 'error', text: message });
      } else {
        setPoliciesFeedback({ type: 'error', text: message });
      }
      setRbacConfirm(null);
    } finally {
      setRbacDeleting(false);
    }
  };

  // Workspace Backup handlers
  const handleSaveWorkspace = async (e: React.FormEvent) => {
    e.preventDefault();
    if (!activeOrg) return;
    setSavingWorkspace(true);
    setWorkspaceMsg(null);
    try {
      const res = await fetch(apiUrl(`/api/orgs/${encodeURIComponent(activeOrg.id)}`), {
        method: 'PATCH',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({
          name: workspaceName.trim(),
          slug: workspaceSlug.trim(),
        }),
      });
      const body = await res.json().catch(() => ({}));
      if (!res.ok) {
        throw new Error(extractErrorMessage(body, 'Failed to update workspace'));
      }
      await refreshOrgs();
      setWorkspaceMsg({ type: 'success', text: 'Workspace settings updated.' });
    } catch (err) {
      setWorkspaceMsg({
        type: 'error',
        text: err instanceof Error ? err.message : 'Failed to update workspace',
      });
    } finally {
      setSavingWorkspace(false);
    }
  };

  const handleSetDefaultWorkspace = async () => {
    if (!activeOrg) return;
    setSettingDefault(true);
    setWorkspaceMsg(null);
    try {
      await setDefaultOrg(activeOrg.id);
      setWorkspaceMsg({
        type: 'success',
        text: `${activeOrg.name} is now your default workspace.`,
      });
    } catch (err) {
      setWorkspaceMsg({
        type: 'error',
        text: err instanceof Error ? err.message : 'Failed to set default workspace',
      });
    } finally {
      setSettingDefault(false);
    }
  };

  const handleDeleteWorkspace = async () => {
    if (!activeOrg) return;
    setDeletingWorkspace(true);
    setWorkspaceMsg(null);
    try {
      const deletingId = activeOrg.id;
      const res = await fetch(apiUrl(`/api/orgs/${encodeURIComponent(deletingId)}`), {
        method: 'DELETE',
      });
      const body = await res.json().catch(() => ({}));
      if (!res.ok) {
        throw new Error(extractErrorMessage(body, 'Failed to delete workspace'));
      }
      if (userEmail) {
        invalidateSwrCache(userEmail, undefined, deletingId);
      }
      setDeleteDialogOpen(false);
      await refreshOrgs();
      setWorkspaceMsg({ type: 'success', text: 'Workspace deleted.' });
    } catch (err) {
      setWorkspaceMsg({
        type: 'error',
        text: err instanceof Error ? err.message : 'Failed to delete workspace',
      });
      setDeleteDialogOpen(false);
    } finally {
      setDeletingWorkspace(false);
    }
  };

  const handleExportWorkspace = async () => {
    if (!activeOrg) return;
    if (includeSecrets && exportPassphrase.trim().length < 8) {
      setExportFeedback({
        type: 'error',
        text: 'Passphrase must be at least 8 characters when including secrets.',
      });
      return;
    }

    setExporting(true);
    setExportFeedback(null);
    try {
      const res = await fetch(apiUrl(`/api/orgs/${encodeURIComponent(activeOrg.id)}/export`), {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({
          includeSecrets,
          passphrase: includeSecrets ? exportPassphrase : null,
        }),
      });
      const body = (await res.json().catch(() => ({}))) as OrgExportResult & { detail?: string };
      if (!res.ok) {
        throw new Error(extractErrorMessage(body, 'Failed to export workspace backup'));
      }

      const serialized = JSON.stringify(body, null, 2);
      if (typeof URL !== 'undefined' && typeof URL.createObjectURL === 'function') {
        const blob = new Blob([serialized], { type: 'application/json' });
        const objectUrl = URL.createObjectURL(blob);
        const link = document.createElement('a');
        link.href = objectUrl;
        link.download = `${activeOrg.slug || 'tesserak-workspace'}-backup.json`;
        document.body.appendChild(link);
        link.click();
        link.remove();
        if (typeof URL.revokeObjectURL === 'function') {
          URL.revokeObjectURL(objectUrl);
        }
      }

      setExportPassphrase('');
      setExportFeedback({
        type: 'success',
        text: includeSecrets
          ? 'Encrypted workspace bundle exported (.json).'
          : 'Redacted workspace bundle exported (.json).',
      });
    } catch (err) {
      setExportFeedback({
        type: 'error',
        text: err instanceof Error ? err.message : 'Failed to export workspace backup',
      });
    } finally {
      setExporting(false);
    }
  };

  const handleBundleFileSelect = async (e: React.ChangeEvent<HTMLInputElement>) => {
    const file = e.target.files?.[0];
    if (!file) return;
    setImportFileName(file.name);
    setImportFeedback(null);
    try {
      const text = await file.text();
      setImportJsonText(text);
    } catch {
      setImportFeedback({ type: 'error', text: 'Failed to read the selected JSON file.' });
    }
  };

  const handleImportWorkspace = async (e: React.FormEvent) => {
    e.preventDefault();
    setImportFeedback(null);

    let parsedBundle: Record<string, any>;
    try {
      parsedBundle = JSON.parse(importJsonText);
    } catch {
      setImportFeedback({ type: 'error', text: 'Bundle JSON is invalid. Please paste or upload valid JSON.' });
      return;
    }

    if (parsedBundle?.schemaVersion !== 'tesserak.org.bundle/v1') {
      setImportFeedback({
        type: 'error',
        text: 'Unsupported bundle schemaVersion. Expected "tesserak.org.bundle/v1".',
      });
      return;
    }

    setImporting(true);
    try {
      const res = await fetch(apiUrl('/api/orgs/import'), {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({
          bundle: parsedBundle,
          ...(importPassphrase ? { passphrase: importPassphrase } : {}),
          ...(importTargetName.trim() ? { targetName: importTargetName.trim() } : {}),
          ...(importTargetSlug.trim() ? { targetSlug: importTargetSlug.trim() } : {}),
        }),
      });
      const body = (await res.json().catch(() => ({}))) as OrgImportResult & {
        id?: string;
        detail?: string;
      };
      if (!res.ok) {
        throw new Error(extractErrorMessage(body, 'Failed to import workspace bundle'));
      }

      const importedOrg = body?.organization || (body?.id ? (body as any) : null);
      const skipped = Array.isArray(body?.skippedAwsConnections) ? body.skippedAwsConnections : [];
      let successText = `Imported workspace "${importedOrg?.name || 'Workspace'}" successfully.`;
      if (skipped.length > 0) {
        const alreadyConnected = skipped.filter((s) => s.reason === 'already_connected');
        const duplicated = skipped.filter((s) => s.reason === 'duplicate_in_bundle');
        const fragments: string[] = [];
        if (alreadyConnected.length) {
          fragments.push(
            `${alreadyConnected.length} already connected in Tesserak (${alreadyConnected
              .map((s) => s.accountId)
              .join(', ')})`
          );
        }
        if (duplicated.length) {
          fragments.push(
            `${duplicated.length} duplicated within the bundle (${duplicated.map((s) => s.accountId).join(', ')})`
          );
        }
        successText += ` Skipped ${skipped.length} AWS connector(s): ${fragments.join('; ')}.`;
      }
      if (importedOrg?.id && importedOrg.id !== activeOrg?.id) {
        try {
          sessionStorage.setItem(
            SETTINGS_FLASH_KEY,
            JSON.stringify({
              tab: 'backup',
              importFeedback: { type: 'success', text: successText },
            })
          );
        } catch {
          // Ignore sessionStorage errors
        }
      }
      const refreshedOrgs = await refreshOrgs();
      if (importedOrg?.id && refreshedOrgs.some((o) => o.id === importedOrg.id)) {
        switchOrg(importedOrg.id);
      }

      setImportJsonText('');
      setImportFileName('');
      setImportPassphrase('');
      setImportTargetName('');
      setImportTargetSlug('');
      setImportFeedback({
        type: 'success',
        text: successText,
      });
    } catch (err) {
      setImportFeedback({
        type: 'error',
        text: err instanceof Error ? err.message : 'Failed to import workspace bundle',
      });
    } finally {
      setImporting(false);
    }
  };

  const rbacConfirmContent = (() => {
    if (!rbacConfirm) return { title: '', description: null as React.ReactNode, confirmLabel: 'Confirm Delete' };
    switch (rbacConfirm.kind) {
      case 'member':
        return {
          title: 'Remove Organization Member',
          description: (
            <>
              Remove <strong>{rbacConfirm.email}</strong> from <strong>{activeOrg?.name}</strong>? Their
              organization memberships, group assignments, and direct policy bindings will be revoked.
            </>
          ),
          confirmLabel: 'Remove Member',
        };
      case 'invite':
        return {
          title: 'Revoke Organization Invite',
          description: (
            <>
              Revoke the pending invite for <strong>{rbacConfirm.invite.email}</strong>? The invite token
              will no longer be accepted.
            </>
          ),
          confirmLabel: 'Revoke Invite',
        };
      case 'group':
        return {
          title: 'Delete Group',
          description: (
            <>
              Permanently delete group <strong>{rbacConfirm.group.name}</strong> and its member/policy
              associations?
            </>
          ),
          confirmLabel: 'Delete Group',
        };
      case 'policy':
        return {
          title: 'Delete Access Policy',
          description: (
            <>
              Delete custom policy <strong>{rbacConfirm.policy.name}</strong> and all associated user/group
              bindings?
            </>
          ),
          confirmLabel: 'Delete Policy',
        };
      case 'binding':
        return {
          title: 'Remove Policy Binding',
          description: (
            <>
              Unbind <strong>{rbacConfirm.label}</strong>? Affected members will immediately lose the
              permissions granted or denied by this binding.
            </>
          ),
          confirmLabel: 'Remove Binding',
        };
    }
  })();

  return (
    <Box sx={{ display: 'flex', flexDirection: 'column', gap: 3 }}>
      <Box>
        <Typography variant="h4" sx={{ fontWeight: 800, color: '#09090b', letterSpacing: '-0.02em' }}>
          Platform Settings
        </Typography>
        <Typography variant="body2" sx={{ color: '#475569' }}>
          Manage Auth0 Single Sign-On status, team access control (RBAC), custom policies, workspace configuration, and backup portability.
        </Typography>
      </Box>

      <Box sx={{ borderBottom: 1, borderColor: 'divider' }}>
        <Tabs
          value={activeTab}
          onChange={(_, val) => setActiveTab(val)}
          aria-label="Platform settings sections"
          sx={{ '& .MuiTabs-flexContainer': { flexWrap: 'wrap' } }}
        >
          <Tab value="general" label="General & Auth0" sx={{ fontWeight: 700, textTransform: 'none' }} />
          <Tab
            value="members"
            label={pendingInvites.length > 0 ? `Members & Invites (${pendingInvites.length})` : 'Members & Invites'}
            sx={{ fontWeight: 700, textTransform: 'none' }}
          />
          <Tab value="groups" label="Groups" sx={{ fontWeight: 700, textTransform: 'none' }} />
          <Tab value="policies" label="Custom Policies" sx={{ fontWeight: 700, textTransform: 'none' }} />
          <Tab value="preview" label="Effective Access Preview" sx={{ fontWeight: 700, textTransform: 'none' }} />
          <Tab value="backup" label="Workspace & Backup" sx={{ fontWeight: 700, textTransform: 'none' }} />
        </Tabs>
      </Box>

      {/* 1. General & Auth0 */}
      {activeTab === 'general' && (
        <Grid container spacing={3}>
          <Grid item xs={12} md={6}>
            <Perspective3DCard sx={{ p: 3, height: '100%' }}>
              <Box sx={{ display: 'flex', alignItems: 'center', gap: 1.25, mb: 2 }}>
                <KeyIcon sx={{ color: '#2563eb' }} />
                <Typography variant="h6" sx={{ fontWeight: 700, color: '#09090b' }}>
                  Auth0 SSO & Identity Status
                </Typography>
              </Box>

              <Box sx={{ display: 'flex', gap: 1, flexWrap: 'wrap', mb: 2 }}>
                <Chip
                  label={isAuth0Configured ? 'Frontend Auth0 Active' : 'Frontend: Local Fallback'}
                  sx={{
                    bgcolor: isAuth0Configured ? '#eff6ff' : '#09090b',
                    color: isAuth0Configured ? '#1d4ed8' : '#ffffff',
                    fontWeight: 700,
                  }}
                />
                <Chip
                  label={
                    authStatusError
                      ? 'Backend Status Unreachable'
                      : backendAuthStatus === null
                      ? 'Checking Backend Auth...'
                      : backendAuthStatus.auth0Configured
                      ? 'Backend JWT Verification Active'
                      : backendAuthStatus.domainConfigured && !backendAuthStatus.audienceConfigured
                      ? 'Backend Auth0 Audience Missing'
                      : backendAuthStatus.devHeaderAuthEnabled ||
                        backendAuthStatus.mode === 'dev-header'
                      ? 'Backend: Dev Header Mode'
                      : 'Backend Session Auth Active'
                  }
                  variant="outlined"
                  color={
                    authStatusError ||
                    (backendAuthStatus !== null &&
                      !backendAuthStatus.auth0Configured &&
                      Boolean(backendAuthStatus.domainConfigured) &&
                      !backendAuthStatus.audienceConfigured)
                      ? 'warning'
                      : 'default'
                  }
                  sx={{
                    borderColor:
                      authStatusError ||
                      (backendAuthStatus !== null &&
                        !backendAuthStatus.auth0Configured &&
                        Boolean(backendAuthStatus.domainConfigured) &&
                        !backendAuthStatus.audienceConfigured)
                        ? '#f59e0b'
                        : '#2563eb',
                    color: '#09090b',
                    fontWeight: 600,
                  }}
                />
                {backendAuthStatus?.database === 'postgresql' && (
                  <Chip
                    label="PostgreSQL Active"
                    sx={{ bgcolor: '#ecfdf5', color: '#047857', fontWeight: 700 }}
                  />
                )}
              </Box>

              <Alert severity="info" sx={{ mb: 2 }}>
                {isAuth0Configured ? (
                  <>
                    Signed in as <strong>{sessionUser?.email}</strong> via Auth0 Universal Login SSO.
                  </>
                ) : backendAuthStatus?.devHeaderAuthEnabled ||
                  backendAuthStatus?.mode === 'dev-header' ? (
                  <>
                    Signed in as <strong>{sessionUser?.email}</strong> ({sessionUser?.authProvider || 'local'}).
                    Copy <code>frontend/.env.example</code> to <code>frontend/.env</code> with your Auth0 tenant domain and SPA Client ID to activate Universal Login redirects.
                  </>
                ) : (
                  <>
                    Signed in as <strong>{sessionUser?.email}</strong> ({sessionUser?.authProvider || 'email'}). Signed session authentication is active.
                  </>
                )}
              </Alert>
            </Perspective3DCard>
          </Grid>

          <Grid item xs={12} md={6}>
            <Perspective3DCard sx={{ p: 3, height: '100%' }}>
              <Box sx={{ display: 'flex', alignItems: 'center', gap: 1.25, mb: 2 }}>
                <SecurityIcon sx={{ color: '#2563eb' }} />
                <Typography variant="h6" sx={{ fontWeight: 700, color: '#09090b' }}>
                  Control Plane Automation
                </Typography>
              </Box>

              <Box sx={{ display: 'flex', flexDirection: 'column', gap: 1.25 }}>
                <FormControlLabel
                  control={<Switch checked={autoReconcile} onChange={(e) => setAutoReconcile(e.target.checked)} />}
                  label="Continuous Cloud Resource State & Drift Monitoring"
                />
                <FormControlLabel
                  control={<Switch checked={finopsAlerts} onChange={(e) => setFinopsAlerts(e.target.checked)} />}
                  label="Route High-Cost Provisioning (> $250/mo) to Guardrail Approvals"
                />
                <FormControlLabel
                  control={<Switch checked={ephemeralReap} onChange={(e) => setEphemeralReap(e.target.checked)} />}
                  label="Auto-Cleanup Ephemeral PR Preview Environments after 24h"
                />
              </Box>

              <Box sx={{ mt: 2, p: 1.75, borderRadius: 2, bgcolor: '#09090b', color: '#ffffff', display: 'flex', alignItems: 'center', gap: 1.2 }}>
                <NotificationsIcon sx={{ color: '#60a5fa' }} />
                <Typography variant="caption" sx={{ color: '#e2e8f0' }}>
                  Theme Mode: Obsidian Black + Pure White + Electric Blue (MUI v5 3D Perspective)
                </Typography>
              </Box>
            </Perspective3DCard>
          </Grid>
        </Grid>
      )}

      {/* 2. Members & Invites */}
      {activeTab === 'members' && (
        <Grid container spacing={3}>
          {membersFeedback && (
            <Grid item xs={12}>
              <Alert severity={membersFeedback.type} onClose={() => setMembersFeedback(null)}>
                {membersFeedback.text}
              </Alert>
            </Grid>
          )}

          {/* Pending Incoming Invites */}
          <Grid item xs={12}>
            <Perspective3DCard sx={{ p: 3 }}>
              <Box sx={{ display: 'flex', alignItems: 'center', justifyContent: 'space-between', mb: 1.5, flexWrap: 'wrap', gap: 1 }}>
                <Box sx={{ display: 'flex', alignItems: 'center', gap: 1.25 }}>
                  <AcceptIcon sx={{ color: '#2563eb' }} />
                  <Typography variant="h6" sx={{ fontWeight: 700, color: '#09090b' }}>
                    Pending Incoming Invites
                  </Typography>
                </Box>
                <Button
                  size="small"
                  variant="outlined"
                  startIcon={<RefreshIcon />}
                  onClick={() => void loadPendingIncomingInvites()}
                >
                  Check Invites
                </Button>
              </Box>

              {pendingInvites.length === 0 ? (
                <Typography variant="body2" sx={{ color: '#64748b' }}>
                  No pending organization invites addressed to {userEmail || 'your account'}.
                </Typography>
              ) : (
                <TableContainer>
                  <Table size="small">
                    <TableHead>
                      <TableRow>
                        <TableCell sx={{ fontWeight: 700 }}>Organization</TableCell>
                        <TableCell sx={{ fontWeight: 700 }}>Role</TableCell>
                        <TableCell sx={{ fontWeight: 700 }}>Invited By</TableCell>
                        <TableCell align="right" sx={{ fontWeight: 700 }}>Action</TableCell>
                      </TableRow>
                    </TableHead>
                    <TableBody>
                      {pendingInvites.map((inv) => (
                        <TableRow key={inv.id}>
                          <TableCell>
                            <Typography variant="body2" sx={{ fontWeight: 600 }}>
                              {inv.orgName || inv.orgId}
                            </Typography>
                          </TableCell>
                          <TableCell>
                            <Chip size="small" label={inv.baseRole} sx={{ textTransform: 'capitalize', fontWeight: 600 }} />
                          </TableCell>
                          <TableCell>{inv.invitedBy || 'Workspace Admin'}</TableCell>
                          <TableCell align="right">
                            <Button
                              size="small"
                              variant="contained"
                              disabled={acceptingInviteId === inv.id}
                              onClick={() => void handleAcceptPendingInvite(inv)}
                            >
                              {acceptingInviteId === inv.id ? 'Accepting...' : 'Accept Invite'}
                            </Button>
                          </TableCell>
                        </TableRow>
                      ))}
                    </TableBody>
                  </Table>
                </TableContainer>
              )}
            </Perspective3DCard>
          </Grid>

          {/* Org Members List */}
          <Grid item xs={12} lg={7}>
            <Perspective3DCard sx={{ p: 3, height: '100%' }}>
              <Box sx={{ display: 'flex', alignItems: 'center', justifyContent: 'space-between', mb: 2 }}>
                <Box sx={{ display: 'flex', alignItems: 'center', gap: 1.25 }}>
                  <AdminIcon sx={{ color: '#2563eb' }} />
                  <Typography variant="h6" sx={{ fontWeight: 700, color: '#09090b' }}>
                    Organization Members
                  </Typography>
                </Box>
                <Chip size="small" label={`${members.length} members`} sx={{ fontWeight: 700 }} />
              </Box>

              {members.length === 0 ? (
                <Alert severity="info">No organization members loaded for this workspace yet.</Alert>
              ) : (
                <TableContainer>
                  <Table size="small">
                    <TableHead>
                      <TableRow>
                        <TableCell sx={{ fontWeight: 700 }}>Member Email</TableCell>
                        <TableCell sx={{ fontWeight: 700 }}>Base Role</TableCell>
                        <TableCell align="right" sx={{ fontWeight: 700 }}>Actions</TableCell>
                      </TableRow>
                    </TableHead>
                    <TableBody>
                      {members.map((member) => (
                        <TableRow key={member.userEmail}>
                          <TableCell>
                            <Typography variant="body2" sx={{ fontWeight: 600, color: '#09090b' }}>
                              {member.userEmail}
                            </Typography>
                            {((member.groupNames && member.groupNames.length > 0) ||
                              (member.groupIds && member.groupIds.length > 0) ||
                              (member.groups && member.groups.length > 0)) && (
                              <Box sx={{ display: 'flex', gap: 0.5, flexWrap: 'wrap', mt: 0.5 }}>
                                {(member.groupNames && member.groupNames.length > 0
                                  ? member.groupNames
                                  : member.groupIds && member.groupIds.length > 0
                                  ? member.groupIds.map((id) => groupNameMap.get(id) || id)
                                  : (member.groups || []).map((g) =>
                                      typeof g === 'string' ? groupNameMap.get(g) || g : g.name
                                    )
                                ).map((label, idx) => (
                                  <Chip key={`${label}-${idx}`} size="small" label={label} variant="outlined" />
                                ))}
                              </Box>
                            )}
                          </TableCell>
                          <TableCell>
                            <FormControl size="small" sx={{ minWidth: 130 }}>
                              <Select
                                aria-label={`Role for ${member.userEmail}`}
                                value={member.baseRole}
                                disabled={
                                  isPersonalWorkspace ||
                                  !canManageMembers ||
                                  updatingMemberEmail === member.userEmail
                                }
                                onChange={(e) =>
                                  void handleUpdateMemberRole(
                                    member.userEmail,
                                    e.target.value as OrgBaseRole
                                  )
                                }
                              >
                                {BASE_ROLES.map((r) => (
                                  <MenuItem key={r} value={r} sx={{ textTransform: 'capitalize' }}>
                                    {r}
                                  </MenuItem>
                                ))}
                              </Select>
                            </FormControl>
                          </TableCell>
                          <TableCell align="right">
                            <Tooltip title={`Remove ${member.userEmail}`}>
                              <span>
                                <IconButton
                                  aria-label={`Remove member ${member.userEmail}`}
                                  color="error"
                                  size="small"
                                  disabled={isPersonalWorkspace || !canManageMembers}
                                  onClick={() =>
                                    setRbacConfirm({ kind: 'member', email: member.userEmail })
                                  }
                                >
                                  <DeleteIcon fontSize="small" />
                                </IconButton>
                              </span>
                            </Tooltip>
                          </TableCell>
                        </TableRow>
                      ))}
                    </TableBody>
                  </Table>
                </TableContainer>
              )}
            </Perspective3DCard>
          </Grid>

          {/* Invite Teammate Form */}
          <Grid item xs={12} lg={5}>
            <Perspective3DCard sx={{ p: 3, height: '100%' }}>
              <Box sx={{ display: 'flex', alignItems: 'center', gap: 1.25, mb: 2 }}>
                <PersonAddIcon sx={{ color: '#2563eb' }} />
                <Typography variant="h6" sx={{ fontWeight: 700, color: '#09090b' }}>
                  Invite Teammate
                </Typography>
              </Box>

              {isPersonalWorkspace && (
                <Alert severity="info" sx={{ mb: 2 }}>
                  <Typography variant="body2" sx={{ mb: 1.25 }}>
                    Personal workspaces are private to a single owner and cannot invite teammates directly.
                  </Typography>
                  <Button
                    size="small"
                    variant="outlined"
                    startIcon={<AddIcon />}
                    onClick={() => {
                      setCreateOrgError(null);
                      setNewOrgName('');
                      setNewOrgSlug('');
                      setCreateOrgOpen(true);
                    }}
                  >
                    Create Organization Workspace
                  </Button>
                </Alert>
              )}

              <Box component="form" onSubmit={handleSendInvite} sx={{ display: 'flex', flexDirection: 'column', gap: 2 }}>
                <TextField
                  label="Teammate Email"
                  type="email"
                  placeholder="engineer@company.io"
                  value={inviteEmail}
                  onChange={(e) => setInviteEmail(e.target.value)}
                  disabled={isPersonalWorkspace || !canManageMembers || sendingInvite}
                  required
                  fullWidth
                />

                <FormControl fullWidth>
                  <InputLabel id="invite-base-role-label">Base Role</InputLabel>
                  <Select
                    labelId="invite-base-role-label"
                    label="Base Role"
                    value={inviteRole}
                    disabled={isPersonalWorkspace || !canManageMembers || sendingInvite}
                    onChange={(e) => setInviteRole(e.target.value as OrgBaseRole)}
                  >
                    {BASE_ROLES.map((role) => (
                      <MenuItem key={role} value={role} sx={{ textTransform: 'capitalize' }}>
                        {role}
                      </MenuItem>
                    ))}
                  </Select>
                </FormControl>

                <FormControl fullWidth>
                  <InputLabel id="invite-groups-label">Pre-Assign Groups (Optional)</InputLabel>
                  <Select
                    labelId="invite-groups-label"
                    multiple
                    value={inviteGroupIds}
                    disabled={isPersonalWorkspace || !canManageMembers || sendingInvite || groups.length === 0}
                    onChange={(e) => {
                      const val = e.target.value;
                      setInviteGroupIds(typeof val === 'string' ? val.split(',') : val);
                    }}
                    input={<OutlinedInput label="Pre-Assign Groups (Optional)" />}
                    renderValue={(selected) => (
                      <Box sx={{ display: 'flex', flexWrap: 'wrap', gap: 0.5 }}>
                        {(selected as string[]).map((gid) => (
                          <Chip key={gid} size="small" label={groupNameMap.get(gid) || gid} />
                        ))}
                      </Box>
                    )}
                  >
                    {groups.map((grp) => (
                      <MenuItem key={grp.id} value={grp.id}>
                        <Checkbox checked={inviteGroupIds.includes(grp.id)} />
                        {grp.name}
                      </MenuItem>
                    ))}
                  </Select>
                </FormControl>

                <Button
                  type="submit"
                  variant="contained"
                  startIcon={<PersonAddIcon />}
                  disabled={isPersonalWorkspace || !canManageMembers || sendingInvite || !inviteEmail.trim()}
                >
                  {sendingInvite ? 'Sending Invite...' : 'Send Invite'}
                </Button>
              </Box>
            </Perspective3DCard>
          </Grid>

          {/* Pending Outgoing Org Invites */}
          <Grid item xs={12}>
            <Perspective3DCard sx={{ p: 3 }}>
              <Typography variant="h6" sx={{ fontWeight: 700, color: '#09090b', mb: 2 }}>
                Outgoing Organization Invites
              </Typography>

              {latestInviteToken && (
                <Alert
                  severity="info"
                  sx={{ mb: 2 }}
                  action={
                    <Button
                      size="small"
                      startIcon={<CopyIcon />}
                      onClick={() => {
                        if (navigator.clipboard?.writeText) {
                          void navigator.clipboard.writeText(latestInviteToken.token);
                        }
                        setMembersFeedback({
                          type: 'success',
                          text: `Copied invite token for ${latestInviteToken.email} to clipboard.`,
                        });
                      }}
                    >
                      Copy Token
                    </Button>
                  }
                >
                  Invite token for <strong>{latestInviteToken.email}</strong>:{' '}
                  <code>{latestInviteToken.token}</code>
                </Alert>
              )}

              {orgInvites.length === 0 ? (
                <Typography variant="body2" sx={{ color: '#64748b' }}>
                  No outgoing invites created for this workspace yet.
                </Typography>
              ) : (
                <TableContainer>
                  <Table size="small">
                    <TableHead>
                      <TableRow>
                        <TableCell sx={{ fontWeight: 700 }}>Invitee</TableCell>
                        <TableCell sx={{ fontWeight: 700 }}>Role</TableCell>
                        <TableCell sx={{ fontWeight: 700 }}>Groups</TableCell>
                        <TableCell sx={{ fontWeight: 700 }}>Status</TableCell>
                        <TableCell align="right" sx={{ fontWeight: 700 }}>Actions</TableCell>
                      </TableRow>
                    </TableHead>
                    <TableBody>
                      {orgInvites.map((inv) => (
                        <TableRow key={inv.id}>
                          <TableCell>{inv.email}</TableCell>
                          <TableCell>
                            <Chip size="small" label={inv.baseRole} sx={{ textTransform: 'capitalize' }} />
                          </TableCell>
                          <TableCell>
                            {inv.groupIds.length > 0
                              ? inv.groupIds.map((gid) => groupNameMap.get(gid) || gid).join(', ')
                              : '—'}
                          </TableCell>
                          <TableCell>
                            <Chip
                              size="small"
                              label={inv.status}
                              color={
                                inv.status === 'pending'
                                  ? 'primary'
                                  : inv.status === 'accepted'
                                  ? 'success'
                                  : 'default'
                              }
                            />
                          </TableCell>
                          <TableCell align="right">
                            <Box sx={{ display: 'inline-flex', gap: 0.5 }}>
                              {(inv.token || inv.inviteUrl) && (
                                <Tooltip title="Copy invite token">
                                  <IconButton
                                    aria-label={`Copy invite token for ${inv.email}`}
                                    size="small"
                                    onClick={() => void handleCopyInviteToken(inv)}
                                  >
                                    <CopyIcon fontSize="small" />
                                  </IconButton>
                                </Tooltip>
                              )}
                              {inv.status === 'pending' && canManageMembers && (
                                <Tooltip title={`Revoke invite for ${inv.email}`}>
                                  <IconButton
                                    aria-label={`Revoke invite ${inv.email}`}
                                    size="small"
                                    color="error"
                                    onClick={() => setRbacConfirm({ kind: 'invite', invite: inv })}
                                  >
                                    <DeleteIcon fontSize="small" />
                                  </IconButton>
                                </Tooltip>
                              )}
                            </Box>
                          </TableCell>
                        </TableRow>
                      ))}
                    </TableBody>
                  </Table>
                </TableContainer>
              )}
            </Perspective3DCard>
          </Grid>
        </Grid>
      )}

      {/* 3. Groups */}
      {activeTab === 'groups' && (
        <Grid container spacing={3}>
          {groupsFeedback && (
            <Grid item xs={12}>
              <Alert severity={groupsFeedback.type} onClose={() => setGroupsFeedback(null)}>
                {groupsFeedback.text}
              </Alert>
            </Grid>
          )}

          <Grid item xs={12} md={5}>
            <Perspective3DCard sx={{ p: 3 }}>
              <Box sx={{ display: 'flex', alignItems: 'center', gap: 1.25, mb: 2 }}>
                <GroupAddIcon sx={{ color: '#2563eb' }} />
                <Typography variant="h6" sx={{ fontWeight: 700, color: '#09090b' }}>
                  {editingGroupId ? 'Edit Group' : 'Create Group'}
                </Typography>
              </Box>

              <Box component="form" onSubmit={handleSaveGroup} sx={{ display: 'flex', flexDirection: 'column', gap: 2 }}>
                <TextField
                  label="Group Name"
                  placeholder="payments-oncall"
                  value={groupName}
                  onChange={(e) => setGroupName(e.target.value)}
                  disabled={!canManageGroups || savingGroup}
                  required
                  fullWidth
                />
                <TextField
                  label="Group Description"
                  placeholder="Engineers managing payments namespace workloads"
                  value={groupDescription}
                  onChange={(e) => setGroupDescription(e.target.value)}
                  disabled={!canManageGroups || savingGroup}
                  multiline
                  minRows={2}
                  fullWidth
                />
                <Box sx={{ display: 'flex', gap: 1 }}>
                  <Button
                    type="submit"
                    variant="contained"
                    disabled={!canManageGroups || savingGroup || !groupName.trim()}
                  >
                    {savingGroup ? 'Saving...' : editingGroupId ? 'Update Group' : 'Create Group'}
                  </Button>
                  {editingGroupId && (
                    <Button
                      variant="outlined"
                      onClick={() => {
                        setEditingGroupId(null);
                        setGroupName('');
                        setGroupDescription('');
                      }}
                    >
                      Cancel Edit
                    </Button>
                  )}
                </Box>
              </Box>
            </Perspective3DCard>
          </Grid>

          <Grid item xs={12} md={7}>
            <Perspective3DCard sx={{ p: 3 }}>
              <Box sx={{ display: 'flex', alignItems: 'center', gap: 1.25, mb: 2 }}>
                <GroupsIcon sx={{ color: '#2563eb' }} />
                <Typography variant="h6" sx={{ fontWeight: 700, color: '#09090b' }}>
                  Organization Groups
                </Typography>
              </Box>

              {groups.length === 0 ? (
                <Typography variant="body2" sx={{ color: '#64748b' }}>
                  No groups created yet. Create a group to bundle teammates and attach custom RBAC policies.
                </Typography>
              ) : (
                <Box sx={{ display: 'flex', flexDirection: 'column', gap: 2 }}>
                  {groups.map((group) => {
                    const isManaging = managingGroupId === group.id;
                    return (
                      <Box
                        key={group.id}
                        sx={{
                          p: 2,
                          borderRadius: 2,
                          border: '1px solid rgba(15, 23, 42, 0.12)',
                          bgcolor: '#f8fafc',
                        }}
                      >
                        <Box sx={{ display: 'flex', justifyContent: 'space-between', alignItems: 'flex-start', gap: 1, flexWrap: 'wrap' }}>
                          <Box>
                            <Typography variant="subtitle1" sx={{ fontWeight: 700, color: '#09090b' }}>
                              {group.name}
                            </Typography>
                            {group.description && (
                              <Typography variant="body2" sx={{ color: '#475569' }}>
                                {group.description}
                              </Typography>
                            )}
                          </Box>
                          <Box sx={{ display: 'flex', gap: 0.75, alignItems: 'center' }}>
                            <Chip size="small" label={`${group.members.length} members`} />
                            <Button
                              size="small"
                              variant="outlined"
                              disabled={!canManageGroups}
                              onClick={() => handleOpenGroupMembers(group)}
                            >
                              Manage Members
                            </Button>
                            <IconButton
                              aria-label={`Edit group ${group.name}`}
                              size="small"
                              disabled={!canManageGroups}
                              onClick={() => {
                                setEditingGroupId(group.id);
                                setGroupName(group.name);
                                setGroupDescription(group.description || '');
                              }}
                            >
                              <EditIcon fontSize="small" />
                            </IconButton>
                            <IconButton
                              aria-label={`Delete group ${group.name}`}
                              size="small"
                              color="error"
                              disabled={!canManageGroups}
                              onClick={() => setRbacConfirm({ kind: 'group', group })}
                            >
                              <DeleteIcon fontSize="small" />
                            </IconButton>
                          </Box>
                        </Box>

                        <Box sx={{ display: 'flex', gap: 0.75, flexWrap: 'wrap', mt: 1.25 }}>
                          {group.members.length === 0 ? (
                            <Typography variant="caption" sx={{ color: '#64748b' }}>
                              No members assigned
                            </Typography>
                          ) : (
                            group.members.map((email) => (
                              <Chip key={email} size="small" label={email} variant="outlined" />
                            ))
                          )}
                        </Box>

                        {isManaging && (
                          <Box sx={{ mt: 2, pt: 2, borderTop: '1px solid rgba(15, 23, 42, 0.12)', display: 'flex', flexDirection: 'column', gap: 1.5 }}>
                            <Typography variant="subtitle2" sx={{ fontWeight: 700 }}>
                              Assign Members to {group.name}
                            </Typography>
                            <Box sx={{ display: 'flex', gap: 1, flexWrap: 'wrap' }}>
                              {members.map((m) => {
                                const checked = groupMemberDraft.includes(m.userEmail);
                                return (
                                  <FormControlLabel
                                    key={m.userEmail}
                                    control={
                                      <Checkbox
                                        size="small"
                                        checked={checked}
                                        onChange={() =>
                                          setGroupMemberDraft((prev) =>
                                            checked
                                              ? prev.filter((item) => item !== m.userEmail)
                                              : [...prev, m.userEmail]
                                          )
                                        }
                                      />
                                    }
                                    label={m.userEmail}
                                  />
                                );
                              })}
                            </Box>
                            <Box sx={{ display: 'flex', gap: 1 }}>
                              <TextField
                                size="small"
                                label="Add member email"
                                value={customGroupMemberEmail}
                                onChange={(e) => setCustomGroupMemberEmail(e.target.value)}
                              />
                              <Button
                                size="small"
                                variant="outlined"
                                onClick={() => {
                                  const cleaned = customGroupMemberEmail.trim().toLowerCase();
                                  if (cleaned && !groupMemberDraft.includes(cleaned)) {
                                    setGroupMemberDraft((prev) => [...prev, cleaned]);
                                  }
                                  setCustomGroupMemberEmail('');
                                }}
                              >
                                Add
                              </Button>
                            </Box>
                            <Box sx={{ display: 'flex', gap: 1 }}>
                              <Button
                                size="small"
                                variant="contained"
                                disabled={savingGroupMembers}
                                onClick={() => void handleSaveGroupMembers()}
                              >
                                {savingGroupMembers ? 'Saving...' : 'Save Group Members'}
                              </Button>
                              <Button size="small" onClick={() => setManagingGroupId(null)}>
                                Cancel
                              </Button>
                            </Box>
                          </Box>
                        )}
                      </Box>
                    );
                  })}
                </Box>
              )}
            </Perspective3DCard>
          </Grid>
        </Grid>
      )}

      {/* 4. Custom Policies */}
      {activeTab === 'policies' && (
        <Grid container spacing={3}>
          {policiesFeedback && (
            <Grid item xs={12}>
              <Alert severity={policiesFeedback.type} onClose={() => setPoliciesFeedback(null)}>
                {policiesFeedback.text}
              </Alert>
            </Grid>
          )}

          {/* Visual Rule Builder */}
          <Grid item xs={12} lg={7}>
            <Perspective3DCard sx={{ p: 3 }}>
              <Box sx={{ display: 'flex', alignItems: 'center', justifyContent: 'space-between', flexWrap: 'wrap', gap: 1, mb: 2 }}>
                <Box sx={{ display: 'flex', alignItems: 'center', gap: 1.25 }}>
                  <PolicyIcon sx={{ color: '#2563eb' }} />
                  <Typography variant="h6" sx={{ fontWeight: 700, color: '#09090b' }}>
                    {editingPolicyId ? 'Edit Custom Policy' : 'Visual RBAC Policy Builder'}
                  </Typography>
                </Box>
                <Box sx={{ display: 'flex', gap: 1, flexWrap: 'wrap' }}>
                  <Button size="small" variant="outlined" onClick={handleApplyPodOnlyPreset}>
                    Preset: Pod-Only Namespace
                  </Button>
                  <Button size="small" variant="outlined" color="error" onClick={handleApplyDenySecretsPreset}>
                    + Deny Secrets Rule
                  </Button>
                </Box>
              </Box>

              <Box component="form" onSubmit={handleSavePolicy} sx={{ display: 'flex', flexDirection: 'column', gap: 2 }}>
                <Grid container spacing={2}>
                  <Grid item xs={12} sm={6}>
                    <TextField
                      label="Policy Name"
                      placeholder="payments-pod-operator"
                      value={policyName}
                      onChange={(e) => setPolicyName(e.target.value)}
                      disabled={!canManagePolicies || savingPolicy}
                      required
                      fullWidth
                    />
                  </Grid>
                  <Grid item xs={12} sm={6}>
                    <TextField
                      label="Policy Description"
                      placeholder="Pod view/logs/exec only in payments namespace"
                      value={policyDescription}
                      onChange={(e) => setPolicyDescription(e.target.value)}
                      disabled={!canManagePolicies || savingPolicy}
                      fullWidth
                    />
                  </Grid>
                </Grid>

                {ruleDrafts.map((rule, index) => (
                  <Box
                    key={index}
                    sx={{
                      p: 2,
                      borderRadius: 2,
                      border: rule.effect === 'deny' ? '1px solid #fca5a5' : '1px solid rgba(37, 99, 235, 0.25)',
                      bgcolor: rule.effect === 'deny' ? '#fef2f2' : '#f8fafc',
                      display: 'flex',
                      flexDirection: 'column',
                      gap: 1.5,
                    }}
                  >
                    <Box sx={{ display: 'flex', justifyContent: 'space-between', alignItems: 'center' }}>
                      <Typography variant="subtitle2" sx={{ fontWeight: 700 }}>
                        Rule #{index + 1}
                      </Typography>
                      {ruleDrafts.length > 1 && (
                        <Button
                          size="small"
                          color="error"
                          onClick={() => handleRemoveRuleDraft(index)}
                        >
                          Remove Rule
                        </Button>
                      )}
                    </Box>

                    <Grid container spacing={1.5}>
                      <Grid item xs={12} sm={4}>
                        <FormControl fullWidth size="small">
                          <InputLabel id={`rule-effect-${index}`}>Effect</InputLabel>
                          <Select
                            labelId={`rule-effect-${index}`}
                            label="Effect"
                            value={rule.effect}
                            onChange={(e) =>
                              handleUpdateRuleDraft(index, {
                                effect: e.target.value === 'deny' ? 'deny' : 'allow',
                              })
                            }
                          >
                            <MenuItem value="allow">Allow</MenuItem>
                            <MenuItem value="deny">Deny</MenuItem>
                          </Select>
                        </FormControl>
                      </Grid>
                      <Grid item xs={12} sm={4}>
                        <TextField
                          size="small"
                          label="Clusters (comma-separated)"
                          value={rule.clustersText}
                          onChange={(e) =>
                            handleUpdateRuleDraft(index, { clustersText: e.target.value })
                          }
                          fullWidth
                        />
                      </Grid>
                      <Grid item xs={12} sm={4}>
                        <TextField
                          size="small"
                          label="Namespaces (comma-separated)"
                          value={rule.namespacesText}
                          onChange={(e) =>
                            handleUpdateRuleDraft(index, { namespacesText: e.target.value })
                          }
                          fullWidth
                        />
                      </Grid>
                      <Grid item xs={12}>
                        <TextField
                          size="small"
                          label="K8s Resources (comma-separated)"
                          value={rule.k8sResourcesText}
                          onChange={(e) =>
                            handleUpdateRuleDraft(index, { k8sResourcesText: e.target.value })
                          }
                          helperText={`Common: ${K8S_RESOURCE_PRESETS.join(', ')}`}
                          fullWidth
                        />
                      </Grid>
                      <Grid item xs={12}>
                        <Typography variant="caption" sx={{ fontWeight: 700, color: '#334155', display: 'block', mb: 0.5 }}>
                          K8s Actions
                        </Typography>
                        <Box sx={{ display: 'flex', gap: 0.75, flexWrap: 'wrap' }}>
                          {K8S_ACTION_OPTIONS.map((action) => {
                            const selected = rule.actions.includes(action);
                            return (
                              <Chip
                                key={action}
                                size="small"
                                label={action}
                                clickable
                                color={selected ? 'primary' : 'default'}
                                variant={selected ? 'filled' : 'outlined'}
                                onClick={() => handleToggleRuleAction(index, action)}
                              />
                            );
                          })}
                        </Box>
                      </Grid>
                      <Grid item xs={12}>
                        <TextField
                          size="small"
                          label="Platform Scopes (comma-separated)"
                          placeholder="clusters:read, pipelines:trigger"
                          value={rule.platformScopesText}
                          onChange={(e) =>
                            handleUpdateRuleDraft(index, { platformScopesText: e.target.value })
                          }
                          helperText={`Examples: ${PLATFORM_SCOPE_PRESETS.slice(0, 8).join(', ')}`}
                          fullWidth
                        />
                      </Grid>
                    </Grid>
                  </Box>
                ))}

                <Box sx={{ display: 'flex', gap: 1.5, flexWrap: 'wrap' }}>
                  <Button
                    variant="outlined"
                    startIcon={<AddIcon />}
                    onClick={handleAddRuleDraft}
                  >
                    Add Rule
                  </Button>
                  <Button
                    type="submit"
                    variant="contained"
                    disabled={!canManagePolicies || savingPolicy || !policyName.trim()}
                  >
                    {savingPolicy ? 'Saving...' : editingPolicyId ? 'Update Policy' : 'Save Policy'}
                  </Button>
                  {editingPolicyId && (
                    <Button
                      variant="text"
                      onClick={() => {
                        setEditingPolicyId(null);
                        setPolicyName('');
                        setPolicyDescription('');
                        setRuleDrafts([createEmptyRuleDraft()]);
                      }}
                    >
                      Cancel Edit
                    </Button>
                  )}
                </Box>
              </Box>
            </Perspective3DCard>
          </Grid>

          {/* Bindings & Saved Policies */}
          <Grid item xs={12} lg={5}>
            <Box sx={{ display: 'flex', flexDirection: 'column', gap: 3 }}>
              <Perspective3DCard sx={{ p: 3 }}>
                <Box sx={{ display: 'flex', alignItems: 'center', gap: 1.25, mb: 2 }}>
                  <BindIcon sx={{ color: '#2563eb' }} />
                  <Typography variant="h6" sx={{ fontWeight: 700, color: '#09090b' }}>
                    Bind Policy to User or Group
                  </Typography>
                </Box>

                <Box component="form" onSubmit={handleCreateBinding} sx={{ display: 'flex', flexDirection: 'column', gap: 2 }}>
                  <FormControl fullWidth size="small">
                    <InputLabel id="bind-policy-label">Policy</InputLabel>
                    <Select
                      labelId="bind-policy-label"
                      label="Policy"
                      value={bindingPolicyId}
                      onChange={(e) => setBindingPolicyId(e.target.value)}
                      disabled={!canManagePolicies || policies.length === 0}
                    >
                      {policies.map((p) => (
                        <MenuItem key={p.id} value={p.id}>
                          {p.name}
                        </MenuItem>
                      ))}
                    </Select>
                  </FormControl>

                  <FormControl fullWidth size="small">
                    <InputLabel id="bind-subject-type-label">Subject Type</InputLabel>
                    <Select
                      labelId="bind-subject-type-label"
                      label="Subject Type"
                      value={bindingSubjectType}
                      onChange={(e) => {
                        setBindingSubjectType(e.target.value === 'group' ? 'group' : 'user');
                        setBindingSubjectId('');
                      }}
                    >
                      <MenuItem value="user">User</MenuItem>
                      <MenuItem value="group">Group</MenuItem>
                    </Select>
                  </FormControl>

                  <FormControl fullWidth size="small">
                    <InputLabel id="bind-subject-label">
                      {bindingSubjectType === 'group' ? 'Target Group' : 'Target User'}
                    </InputLabel>
                    <Select
                      labelId="bind-subject-label"
                      label={bindingSubjectType === 'group' ? 'Target Group' : 'Target User'}
                      value={bindingSubjectId}
                      onChange={(e) => setBindingSubjectId(e.target.value)}
                      disabled={!canManagePolicies}
                    >
                      {bindingSubjectType === 'group'
                        ? groups.map((g) => (
                            <MenuItem key={g.id} value={g.id}>
                              {g.name}
                            </MenuItem>
                          ))
                        : members.map((m) => (
                            <MenuItem key={m.userEmail} value={m.userEmail}>
                              {m.userEmail}
                            </MenuItem>
                          ))}
                    </Select>
                  </FormControl>

                  <Button
                    type="submit"
                    variant="contained"
                    disabled={
                      !canManagePolicies || savingBinding || !bindingPolicyId || !bindingSubjectId
                    }
                  >
                    {savingBinding ? 'Binding...' : 'Bind Policy'}
                  </Button>
                </Box>

                <Divider sx={{ my: 2 }} />
                <Typography variant="subtitle2" sx={{ fontWeight: 700, mb: 1 }}>
                  Active Policy Bindings ({bindings.length})
                </Typography>
                {bindings.length === 0 ? (
                  <Typography variant="body2" sx={{ color: '#64748b' }}>
                    No policy bindings configured yet.
                  </Typography>
                ) : (
                  <Box sx={{ display: 'flex', flexDirection: 'column', gap: 1 }}>
                    {bindings.map((b) => {
                      const pName = b.policyName || policyNameMap.get(b.policyId) || b.policyId;
                      const subjectLabel =
                        b.subjectType === 'group'
                          ? groupNameMap.get(b.subjectId) || b.subjectId
                          : b.subjectId;
                      return (
                        <Box
                          key={b.id}
                          sx={{
                            display: 'flex',
                            alignItems: 'center',
                            justifyContent: 'space-between',
                            p: 1,
                            borderRadius: 1.5,
                            bgcolor: '#f8fafc',
                            border: '1px solid rgba(15, 23, 42, 0.08)',
                          }}
                        >
                          <Box sx={{ display: 'flex', alignItems: 'center', gap: 1, flexWrap: 'wrap' }}>
                            <Chip size="small" label={pName} color="primary" variant="outlined" />
                            <Chip size="small" label={`${b.subjectType}: ${subjectLabel}`} />
                          </Box>
                          <IconButton
                            aria-label={`Remove binding ${pName} ${subjectLabel}`}
                            size="small"
                            color="error"
                            disabled={!canManagePolicies}
                            onClick={() =>
                              setRbacConfirm({
                                kind: 'binding',
                                binding: b,
                                label: `${pName} -> ${b.subjectType}:${subjectLabel}`,
                              })
                            }
                          >
                            <DeleteIcon fontSize="small" />
                          </IconButton>
                        </Box>
                      );
                    })}
                  </Box>
                )}
              </Perspective3DCard>
            </Box>
          </Grid>

          {/* Saved Policies Catalog */}
          <Grid item xs={12}>
            <Perspective3DCard sx={{ p: 3 }}>
              <Typography variant="h6" sx={{ fontWeight: 700, color: '#09090b', mb: 2 }}>
                Saved Custom Policies ({policies.length})
              </Typography>
              {policies.length === 0 ? (
                <Typography variant="body2" sx={{ color: '#64748b' }}>
                  No custom policies defined yet. Use the rule builder above to create fine-grained cluster/namespace rules.
                </Typography>
              ) : (
                <Box sx={{ display: 'flex', flexDirection: 'column', gap: 1.5 }}>
                  {policies.map((pol) => (
                    <Box
                      key={pol.id}
                      sx={{
                        p: 2,
                        borderRadius: 2,
                        border: '1px solid rgba(15, 23, 42, 0.12)',
                        bgcolor: '#f8fafc',
                      }}
                    >
                      <Box sx={{ display: 'flex', justifyContent: 'space-between', alignItems: 'center', mb: 1 }}>
                        <Box>
                          <Typography variant="subtitle1" sx={{ fontWeight: 700 }}>
                            {pol.name}
                          </Typography>
                          {pol.description && (
                            <Typography variant="body2" sx={{ color: '#475569' }}>
                              {pol.description}
                            </Typography>
                          )}
                        </Box>
                        <Box sx={{ display: 'flex', gap: 0.5 }}>
                          <IconButton
                            aria-label={`Edit policy ${pol.name}`}
                            size="small"
                            disabled={!canManagePolicies}
                            onClick={() => handleEditPolicy(pol)}
                          >
                            <EditIcon fontSize="small" />
                          </IconButton>
                          <IconButton
                            aria-label={`Delete policy ${pol.name}`}
                            size="small"
                            color="error"
                            disabled={!canManagePolicies}
                            onClick={() => setRbacConfirm({ kind: 'policy', policy: pol })}
                          >
                            <DeleteIcon fontSize="small" />
                          </IconButton>
                        </Box>
                      </Box>

                      <Box sx={{ display: 'flex', flexDirection: 'column', gap: 0.75 }}>
                        {pol.rules.map((r, i) => (
                          <Box key={i} sx={{ display: 'flex', gap: 0.75, flexWrap: 'wrap', alignItems: 'center' }}>
                            <Chip
                              size="small"
                              label={r.effect.toUpperCase()}
                              color={r.effect === 'deny' ? 'error' : 'success'}
                              sx={{ fontWeight: 700 }}
                            />
                            <Chip size="small" label={`clusters: ${r.clusters.join(',')}`} variant="outlined" />
                            <Chip size="small" label={`ns: ${r.namespaces.join(',')}`} variant="outlined" />
                            <Chip size="small" label={`res: ${r.k8sResources.join(',')}`} variant="outlined" />
                            <Chip size="small" label={`actions: ${r.actions.join(',')}`} variant="outlined" />
                            {r.platformScopes.length > 0 && (
                              <Chip size="small" label={`platform: ${r.platformScopes.join(',')}`} variant="outlined" />
                            )}
                          </Box>
                        ))}
                      </Box>
                    </Box>
                  ))}
                </Box>
              )}
            </Perspective3DCard>
          </Grid>
        </Grid>
      )}

      {/* 5. Effective Access Preview */}
      {activeTab === 'preview' && (
        <Grid container spacing={3}>
          <Grid item xs={12}>
            <Perspective3DCard sx={{ p: 3 }}>
              <Box sx={{ display: 'flex', alignItems: 'center', justifyContent: 'space-between', flexWrap: 'wrap', gap: 2, mb: 2 }}>
                <Box sx={{ display: 'flex', alignItems: 'center', gap: 1.25 }}>
                  <PreviewIcon sx={{ color: '#2563eb' }} />
                  <Typography variant="h6" sx={{ fontWeight: 700, color: '#09090b' }}>
                    Effective Access Preview
                  </Typography>
                </Box>

                <Box sx={{ display: 'flex', alignItems: 'center', gap: 1.5, flexWrap: 'wrap' }}>
                  <FormControl size="small" sx={{ minWidth: 260 }}>
                    <InputLabel id="preview-member-label">Inspect Member</InputLabel>
                    <Select
                      labelId="preview-member-label"
                      label="Inspect Member"
                      value={previewUserEmail}
                      onChange={(e) => {
                        const nextEmail = e.target.value;
                        setPreviewUserEmail(nextEmail);
                        void loadPreview(nextEmail);
                      }}
                    >
                      {members.length > 0 ? (
                        members.map((m) => (
                          <MenuItem key={m.userEmail} value={m.userEmail}>
                            {m.userEmail} ({m.baseRole})
                          </MenuItem>
                        ))
                      ) : userEmail ? (
                        <MenuItem value={userEmail}>{userEmail}</MenuItem>
                      ) : null}
                    </Select>
                  </FormControl>
                  <Button
                    variant="outlined"
                    startIcon={<RefreshIcon />}
                    disabled={previewLoading || !previewUserEmail}
                    onClick={() => void loadPreview(previewUserEmail)}
                  >
                    {previewLoading ? 'Resolving...' : 'Refresh Preview'}
                  </Button>
                </Box>
              </Box>

              {previewError && (
                <Alert severity="error" sx={{ mb: 2 }}>
                  {previewError}
                </Alert>
              )}

              {!previewData ? (
                <Alert severity="info">
                  Select a workspace member to resolve their effective base role, groups, platform scopes,
                  Kubernetes allow/deny rules, and deterministic policy fingerprint.
                </Alert>
              ) : (
                <Box sx={{ display: 'flex', flexDirection: 'column', gap: 2.5 }}>
                  <Box sx={{ display: 'flex', gap: 1.25, flexWrap: 'wrap', alignItems: 'center' }}>
                    <Chip
                      label={`Base Role: ${previewData.baseRole}`}
                      sx={{ bgcolor: '#09090b', color: '#ffffff', fontWeight: 700, textTransform: 'capitalize' }}
                    />
                    <Chip
                      label={previewData.isClusterAdmin ? 'Cluster Admin' : 'Least-Privilege Scoped'}
                      color={previewData.isClusterAdmin ? 'warning' : 'primary'}
                      sx={{ fontWeight: 700 }}
                    />
                    <Chip
                      label={`Fingerprint: ${previewData.policyFingerprint || 'n/a'}`}
                      variant="outlined"
                      sx={{ fontFamily: 'monospace' }}
                    />
                  </Box>

                  <Box>
                    <Typography variant="subtitle2" sx={{ fontWeight: 700, mb: 0.75 }}>
                      Resolved Groups
                    </Typography>
                    <Box sx={{ display: 'flex', gap: 0.75, flexWrap: 'wrap' }}>
                      {previewData.groups.length === 0 ? (
                        <Typography variant="body2" sx={{ color: '#64748b' }}>No group memberships</Typography>
                      ) : (
                        previewData.groups.map((g) => {
                          const label = typeof g === 'string' ? groupNameMap.get(g) || g : g.name;
                          const key = typeof g === 'string' ? g : g.id;
                          return <Chip key={key} size="small" label={label} variant="outlined" />;
                        })
                      )}
                    </Box>
                  </Box>

                  <Box>
                    <Typography variant="subtitle2" sx={{ fontWeight: 700, mb: 0.75 }}>
                      Platform Scopes
                    </Typography>
                    <Box sx={{ display: 'flex', gap: 0.75, flexWrap: 'wrap' }}>
                      {previewData.platformScopes.length === 0 ? (
                        <Typography variant="body2" sx={{ color: '#64748b' }}>None</Typography>
                      ) : (
                        previewData.platformScopes.map((scope) => (
                          <Chip
                            key={scope}
                            size="small"
                            label={scope}
                            sx={{ bgcolor: '#eff6ff', color: '#1d4ed8', fontWeight: 600 }}
                          />
                        ))
                      )}
                    </Box>
                    {previewData.denyPlatformScopes && previewData.denyPlatformScopes.length > 0 && (
                      <Box sx={{ display: 'flex', gap: 0.75, flexWrap: 'wrap', mt: 1 }}>
                        <Typography variant="caption" sx={{ color: '#b91c1c', fontWeight: 700, alignSelf: 'center' }}>
                          Denied Scopes:
                        </Typography>
                        {previewData.denyPlatformScopes.map((scope) => (
                          <Chip
                            key={scope}
                            size="small"
                            label={scope}
                            color="error"
                            variant="outlined"
                          />
                        ))}
                      </Box>
                    )}
                  </Box>

                  <Grid container spacing={2}>
                    <Grid item xs={12} md={6}>
                      <Box sx={{ p: 2, borderRadius: 2, bgcolor: '#f8fafc', border: '1px solid rgba(37, 99, 235, 0.2)' }}>
                        <Typography variant="subtitle2" sx={{ fontWeight: 700, mb: 1, color: '#047857' }}>
                          Effective Allow Rules ({previewData.allowRules.length})
                        </Typography>
                        {previewData.allowRules.length === 0 ? (
                          <Typography variant="body2" sx={{ color: '#64748b' }}>No allow rules</Typography>
                        ) : (
                          <Box sx={{ display: 'flex', flexDirection: 'column', gap: 1 }}>
                            {previewData.allowRules.map((r, idx) => (
                              <Box key={idx} sx={{ display: 'flex', gap: 0.5, flexWrap: 'wrap' }}>
                                <Chip size="small" label={`clusters: ${r.clusters.join(',')}`} />
                                <Chip size="small" label={`ns: ${r.namespaces.join(',')}`} />
                                <Chip size="small" label={`res: ${r.k8sResources.join(',')}`} />
                                <Chip size="small" label={`actions: ${r.actions.join(',')}`} color="success" variant="outlined" />
                              </Box>
                            ))}
                          </Box>
                        )}
                      </Box>
                    </Grid>
                    <Grid item xs={12} md={6}>
                      <Box sx={{ p: 2, borderRadius: 2, bgcolor: '#fef2f2', border: '1px solid #fecaca' }}>
                        <Typography variant="subtitle2" sx={{ fontWeight: 700, mb: 1, color: '#b91c1c' }}>
                          Explicit Deny Rules ({previewData.denyRules.length})
                        </Typography>
                        {previewData.denyRules.length === 0 ? (
                          <Typography variant="body2" sx={{ color: '#64748b' }}>No explicit deny overrides</Typography>
                        ) : (
                          <Box sx={{ display: 'flex', flexDirection: 'column', gap: 1 }}>
                            {previewData.denyRules.map((r, idx) => (
                              <Box key={idx} sx={{ display: 'flex', gap: 0.5, flexWrap: 'wrap' }}>
                                <Chip size="small" label={`clusters: ${r.clusters.join(',')}`} />
                                <Chip size="small" label={`ns: ${r.namespaces.join(',')}`} />
                                <Chip size="small" label={`res: ${r.k8sResources.join(',')}`} />
                                <Chip size="small" label={`actions: ${r.actions.join(',')}`} color="error" variant="outlined" />
                              </Box>
                            ))}
                          </Box>
                        )}
                      </Box>
                    </Grid>
                  </Grid>
                </Box>
              )}
            </Perspective3DCard>
          </Grid>
        </Grid>
      )}

      {/* 6. Workspace & Backup */}
      {activeTab === 'backup' && (
        <Grid container spacing={3}>
          <Grid item xs={12}>
            <Perspective3DCard sx={{ p: 3 }}>
              <Box sx={{ display: 'flex', alignItems: 'center', justifyContent: 'space-between', flexWrap: 'wrap', gap: 1.5, mb: 2 }}>
                <Box sx={{ display: 'flex', alignItems: 'center', gap: 1.25 }}>
                  <BusinessIcon sx={{ color: '#2563eb' }} />
                  <Typography variant="h6" sx={{ fontWeight: 700, color: '#09090b' }}>
                    Active Workspace Settings
                  </Typography>
                </Box>
                {activeOrg && (
                  <Box sx={{ display: 'flex', gap: 1, flexWrap: 'wrap' }}>
                    {orgs.length > 1 && activeOrg.isDefault && (
                      <Chip
                        size="small"
                        icon={<StarIcon sx={{ fontSize: 15, color: '#b45309 !important' }} />}
                        label="Default"
                        sx={{ bgcolor: '#fef3c7', color: '#92400e', fontWeight: 700 }}
                      />
                    )}
                    <Chip
                      size="small"
                      label={activeOrg.isPersonal ? 'Personal' : 'Organization'}
                      sx={{ bgcolor: '#eff6ff', color: '#1d4ed8', fontWeight: 700 }}
                    />
                    <Chip
                      size="small"
                      label={`Role: ${activeOrg.baseRole}`}
                      sx={{ bgcolor: '#09090b', color: '#ffffff', fontWeight: 700, textTransform: 'capitalize' }}
                    />
                  </Box>
                )}
              </Box>

              {workspaceMsg && (
                <Alert severity={workspaceMsg.type} sx={{ mb: 2 }}>
                  {workspaceMsg.text}
                </Alert>
              )}

              {orgsError && (
                <Alert
                  severity="error"
                  sx={{ mb: 2 }}
                  action={
                    <Button color="inherit" size="small" onClick={() => void refreshOrgs()}>
                      Retry
                    </Button>
                  }
                >
                  {orgsError}
                </Alert>
              )}

              {!activeOrg ? (
                !orgsError ? (
                  <Alert
                    severity="info"
                    action={
                      <Button color="inherit" size="small" onClick={() => void refreshOrgs()}>
                        Retry
                      </Button>
                    }
                  >
                    Workspace directory is unavailable. Ensure the backend <code>/api/orgs</code> endpoint is running.
                  </Alert>
                ) : null
              ) : (
                <Box component="form" onSubmit={handleSaveWorkspace} sx={{ display: 'flex', flexDirection: 'column', gap: 2 }}>
                  <Grid container spacing={2}>
                    <Grid item xs={12} md={6}>
                      <TextField
                        label="Workspace Name"
                        value={workspaceName}
                        onChange={(e) => setWorkspaceName(e.target.value)}
                        disabled={!canManageWorkspace || savingWorkspace}
                        fullWidth
                        required
                      />
                    </Grid>
                    <Grid item xs={12} md={6}>
                      <TextField
                        label="Workspace Slug"
                        value={workspaceSlug}
                        onChange={(e) => setWorkspaceSlug(e.target.value)}
                        disabled={!canManageWorkspace || savingWorkspace}
                        fullWidth
                        required
                      />
                    </Grid>
                  </Grid>
                  <Box sx={{ display: 'flex', justifyContent: 'space-between', alignItems: 'center', flexWrap: 'wrap', gap: 1.5 }}>
                    <Box sx={{ display: 'flex', alignItems: 'center', gap: 1.5, flexWrap: 'wrap' }}>
                      <Button
                        type="submit"
                        variant="contained"
                        disabled={!canManageWorkspace || savingWorkspace || !workspaceName.trim()}
                      >
                        {savingWorkspace ? 'Saving...' : 'Save Workspace Details'}
                      </Button>
                      {orgs.length > 1 && !activeOrg.isDefault && (
                        <Button
                          type="button"
                          variant="outlined"
                          startIcon={<StarBorderIcon />}
                          disabled={settingDefault}
                          onClick={() => void handleSetDefaultWorkspace()}
                        >
                          {settingDefault ? 'Setting Default...' : 'Set as Default Workspace'}
                        </Button>
                      )}
                    </Box>
                    <Box sx={{ display: 'flex', alignItems: 'center', gap: 1.5 }}>
                      {isWorkspaceOwner && orgs.length <= 1 && (
                        <Typography variant="caption" color="text.secondary">
                          Your sole remaining workspace cannot be deleted.
                        </Typography>
                      )}
                      {isWorkspaceOwner && orgs.length > 1 && (
                        <Button
                          variant="outlined"
                          color="error"
                          startIcon={<DeleteIcon />}
                          onClick={() => setDeleteDialogOpen(true)}
                        >
                          Delete Workspace
                        </Button>
                      )}
                    </Box>
                  </Box>
                </Box>
              )}
            </Perspective3DCard>
          </Grid>

          <Grid item xs={12} md={6}>
            <Perspective3DCard sx={{ p: 3, height: '100%' }}>
              <Box sx={{ display: 'flex', alignItems: 'center', gap: 1.25, mb: 1.5 }}>
                <DownloadIcon sx={{ color: '#2563eb' }} />
                <Typography variant="h6" sx={{ fontWeight: 700, color: '#09090b' }}>
                  Export Workspace Backup
                </Typography>
              </Box>
              <Typography variant="body2" sx={{ color: '#475569', mb: 2 }}>
                Download a portable <code>tesserak.org.bundle/v1</code> snapshot of clusters, guardrails, pipelines, integrations, and AWS connections.
              </Typography>

              {exportFeedback && (
                <Alert severity={exportFeedback.type} sx={{ mb: 2 }}>
                  {exportFeedback.text}
                </Alert>
              )}

              {!isWorkspaceOwner && (
                <Alert severity="warning" sx={{ mb: 2 }}>
                  Only workspace owners can export workspace bundles.
                </Alert>
              )}

              <Box sx={{ display: 'flex', flexDirection: 'column', gap: 2 }}>
                <FormControlLabel
                  control={
                    <Switch
                      checked={includeSecrets}
                      onChange={(e) => {
                        setIncludeSecrets(e.target.checked);
                        setExportFeedback(null);
                      }}
                      disabled={!isWorkspaceOwner || exporting}
                    />
                  }
                  label="Include encrypted credentials & secrets (PBKDF2 passphrase protected)"
                />

                {includeSecrets && (
                  <TextField
                    type="password"
                    label="Export Passphrase"
                    placeholder="Minimum 8 characters"
                    value={exportPassphrase}
                    onChange={(e) => setExportPassphrase(e.target.value)}
                    helperText="Used to wrap AWS & Git secrets with PBKDF2-HMAC-SHA256 (600,000 iterations)."
                    error={exportPassphrase.length > 0 && exportPassphrase.trim().length < 8}
                    disabled={!isWorkspaceOwner || exporting}
                    fullWidth
                  />
                )}

                <Button
                  variant="contained"
                  startIcon={<DownloadIcon />}
                  disabled={!activeOrg || !isWorkspaceOwner || exporting}
                  onClick={handleExportWorkspace}
                >
                  {exporting ? 'Exporting Bundle...' : 'Export Workspace Bundle'}
                </Button>
              </Box>
            </Perspective3DCard>
          </Grid>

          <Grid item xs={12} md={6}>
            <Perspective3DCard sx={{ p: 3, height: '100%' }}>
              <Box sx={{ display: 'flex', alignItems: 'center', gap: 1.25, mb: 1.5 }}>
                <UploadIcon sx={{ color: '#2563eb' }} />
                <Typography variant="h6" sx={{ fontWeight: 700, color: '#09090b' }}>
                  Import Workspace Backup
                </Typography>
              </Box>
              <Typography variant="body2" sx={{ color: '#475569', mb: 2 }}>
                Restore a <code>tesserak.org.bundle/v1</code> JSON bundle into a new isolated workspace with a freshly wrapped DEK.
              </Typography>

              {importFeedback && (
                <Alert severity={importFeedback.type} sx={{ mb: 2 }}>
                  {importFeedback.text}
                </Alert>
              )}

              <Box component="form" onSubmit={handleImportWorkspace} sx={{ display: 'flex', flexDirection: 'column', gap: 2 }}>
                <Box sx={{ display: 'flex', alignItems: 'center', gap: 1.5, flexWrap: 'wrap' }}>
                  <Button variant="outlined" component="label" startIcon={<UploadIcon />}>
                    Choose Bundle JSON
                    <input
                      type="file"
                      hidden
                      accept=".json,application/json"
                      onChange={handleBundleFileSelect}
                    />
                  </Button>
                  {importFileName && (
                    <Chip size="small" label={importFileName} onDelete={() => setImportFileName('')} />
                  )}
                </Box>

                <TextField
                  label="Bundle JSON"
                  placeholder='{"schemaVersion": "tesserak.org.bundle/v1", ...}'
                  value={importJsonText}
                  onChange={(e) => setImportJsonText(e.target.value)}
                  multiline
                  minRows={3}
                  maxRows={6}
                  fullWidth
                  required
                />

                <Grid container spacing={1.5}>
                  <Grid item xs={12} sm={6}>
                    <TextField
                      label="Target Workspace Name (optional)"
                      value={importTargetName}
                      onChange={(e) => setImportTargetName(e.target.value)}
                      fullWidth
                    />
                  </Grid>
                  <Grid item xs={12} sm={6}>
                    <TextField
                      label="Target Slug (optional)"
                      value={importTargetSlug}
                      onChange={(e) => setImportTargetSlug(e.target.value)}
                      fullWidth
                    />
                  </Grid>
                </Grid>

                <TextField
                  type="password"
                  label="Bundle Passphrase (if secrets included)"
                  value={importPassphrase}
                  onChange={(e) => setImportPassphrase(e.target.value)}
                  fullWidth
                />

                <Divider />

                <Button
                  type="submit"
                  variant="contained"
                  startIcon={<UploadIcon />}
                  disabled={importing || !importJsonText.trim()}
                >
                  {importing ? 'Importing Workspace...' : 'Import Workspace'}
                </Button>
              </Box>
            </Perspective3DCard>
          </Grid>
        </Grid>
      )}

      <ConfirmDeleteDialog
        open={deleteDialogOpen}
        title="Delete Workspace"
        description={
          <>
            Permanently delete workspace <strong>{activeOrg?.name}</strong> and all associated clusters, AWS
            connections, integrations, guardrails, and pipelines? This action cannot be undone.
          </>
        }
        confirmLabel="Delete Workspace"
        loading={deletingWorkspace}
        onCancel={() => setDeleteDialogOpen(false)}
        onConfirm={handleDeleteWorkspace}
      />

      <ConfirmDeleteDialog
        open={Boolean(rbacConfirm)}
        title={rbacConfirmContent.title}
        description={rbacConfirmContent.description}
        confirmLabel={rbacConfirmContent.confirmLabel}
        loading={rbacDeleting}
        onCancel={() => setRbacConfirm(null)}
        onConfirm={handleConfirmRbacDelete}
      />

      <Dialog
        open={createOrgOpen}
        onClose={() => !creatingOrg && setCreateOrgOpen(false)}
        maxWidth="xs"
        fullWidth
      >
        <form onSubmit={handleCreateOrgSubmit}>
          <DialogTitle sx={{ bgcolor: '#09090b', color: '#ffffff', fontWeight: 700 }}>
            Create Organization Workspace
          </DialogTitle>
          <DialogContent sx={{ pt: '20px !important', display: 'flex', flexDirection: 'column', gap: 2 }}>
            {createOrgError && <Alert severity="error">{createOrgError}</Alert>}
            <TextField
              label="Organization Name"
              placeholder="e.g. Acme Platform Team"
              value={newOrgName}
              onChange={(e) => setNewOrgName(e.target.value)}
              required
              autoFocus
              fullWidth
            />
            <TextField
              label="Workspace Slug (optional)"
              placeholder="e.g. acme-platform"
              value={newOrgSlug}
              onChange={(e) => setNewOrgSlug(e.target.value)}
              helperText="Lowercase letters, numbers, and hyphens. Auto-generated if omitted."
              fullWidth
            />
          </DialogContent>
          <DialogActions sx={{ px: 3, pb: 2.5, bgcolor: '#f8fafc' }}>
            <Button
              onClick={() => setCreateOrgOpen(false)}
              disabled={creatingOrg}
              sx={{ color: '#475569' }}
            >
              Cancel
            </Button>
            <Button
              type="submit"
              variant="contained"
              disabled={creatingOrg || !newOrgName.trim()}
              startIcon={creatingOrg ? <CircularProgress size={14} color="inherit" /> : undefined}
            >
              {creatingOrg ? 'Creating...' : 'Create Workspace'}
            </Button>
          </DialogActions>
        </form>
      </Dialog>
    </Box>
  );
};
