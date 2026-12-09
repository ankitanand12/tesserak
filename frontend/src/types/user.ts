export type AccountType = 'individual' | 'organization';

export interface User {
  email: string;
  password: string;
  firstName: string;
  lastName: string;
  accountType?: AccountType;
  organization?: string;
  avatarUrl?: string;
  mobile?: {
    countryCode: string;
    number: string;
  };
}

export interface UserProfile {
  email: string;
  firstName: string;
  lastName: string;
  accountType?: AccountType;
  organization?: string;
  mobile?: {
    countryCode: string;
    number: string;
  };
}

export type OrgBaseRole = 'owner' | 'admin' | 'operator' | 'viewer' | 'custom';

export interface OrgSummary {
  id: string;
  slug: string;
  name: string;
  accountType: AccountType | 'personal' | 'organization' | string;
  baseRole: OrgBaseRole | string;
  isPersonal: boolean;
  isDefault?: boolean;
  memberCount?: number;
  createdAt?: string;
  updatedAt?: string;
}

export type OrganizationSummary = OrgSummary;

export interface CreateOrgPayload {
  name: string;
  slug?: string;
  accountType?: 'personal' | 'organization';
}

export interface OrgExportResult {
  schemaVersion: string;
  exportedAt?: string;
  exportedBy?: string;
  includeSecrets?: boolean;
  organization: {
    id?: string;
    slug: string;
    name: string;
    accountType: string;
  };
  crypto?: Record<string, any> | null;
  data: Record<string, any>;
}

export interface OrgImportResult {
  organization: OrgSummary;
  importedCounts?: Record<string, number>;
  warnings?: string[];
  message?: string;
  skippedAwsConnections?: Array<{
    accountName?: string;
    accountId: string;
    reason: 'already_connected' | 'duplicate_in_bundle';
  }>;
}

export interface PolicyRule {
  effect: 'allow' | 'deny';
  clusters: string[];
  namespaces: string[];
  k8sResources: string[];
  actions: string[];
  platformScopes: string[];
}

export interface EffectivePermissionsSummary {
  orgId: string;
  userEmail: string;
  baseRole: OrgBaseRole | string;
  groupIds?: string[];
  groupNames?: string[];
  groups: Array<{ id: string; name: string } | string>;
  platformScopes: string[];
  denyPlatformScopes?: string[];
  allowRules: PolicyRule[];
  denyRules: PolicyRule[];
  policyFingerprint: string;
  isClusterAdmin: boolean;
  clusterWide?: boolean;
  allowedNamespaces?: string[];
  deniedNamespaces?: string[];
  compiledK8s?: {
    isClusterAdmin?: boolean;
    clusterWide?: boolean;
    namespaces?: Record<string, any[]>;
    clusterRules?: any[];
  };
}

export interface OrgMember {
  orgId?: string;
  userEmail: string;
  baseRole: OrgBaseRole | string;
  joinedAt?: string;
  invitedBy?: string | null;
  groupIds?: string[];
  groupNames?: string[];
  groups?: Array<{ id: string; name: string } | string>;
}

export interface OrgInvite {
  id: string;
  orgId: string;
  email: string;
  baseRole: OrgBaseRole | string;
  groupIds: string[];
  status: 'pending' | 'accepted' | 'revoked' | 'expired' | string;
  invitedBy?: string | null;
  expiresAt?: string | null;
  createdAt?: string | null;
  token?: string;
  inviteUrl?: string;
}

export interface PendingInvite {
  id: string;
  orgId: string;
  orgName?: string;
  orgSlug?: string;
  email: string;
  baseRole: OrgBaseRole | string;
  groupIds?: string[];
  invitedBy?: string | null;
  expiresAt?: string | null;
  createdAt?: string | null;
  token?: string;
}

export interface OrgGroup {
  id: string;
  orgId: string;
  name: string;
  description?: string;
  members: string[];
  createdAt?: string | null;
}

export interface OrgAccessPolicy {
  id: string;
  orgId: string;
  name: string;
  description?: string;
  rules: PolicyRule[];
  createdAt?: string | null;
  updatedAt?: string | null;
}

export interface OrgPolicyBinding {
  id: string;
  orgId: string;
  policyId: string;
  policyName?: string;
  subjectType: 'user' | 'group';
  subjectId: string;
  createdAt?: string | null;
}
