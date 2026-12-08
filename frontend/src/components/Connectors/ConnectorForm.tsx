import React, { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import {
  Alert,
  Box,
  Button,
  Chip,
  CircularProgress,
  Collapse,
  Divider,
  FormControl,
  FormHelperText,
  IconButton,
  InputLabel,
  MenuItem,
  Paper,
  Select,
  Stack,
  TextField,
  ToggleButton,
  ToggleButtonGroup,
  Tooltip,
  Typography,
} from '@mui/material';
import CheckIcon from '@mui/icons-material/Check';
import ContentCopyIcon from '@mui/icons-material/ContentCopy';
import DnsIcon from '@mui/icons-material/Dns';
import DownloadIcon from '@mui/icons-material/Download';
import ExpandLessIcon from '@mui/icons-material/ExpandLess';
import ExpandMoreIcon from '@mui/icons-material/ExpandMore';
import LaunchIcon from '@mui/icons-material/Launch';
import SecurityIcon from '@mui/icons-material/Security';
import StopIcon from '@mui/icons-material/Stop';
import VerifiedUserIcon from '@mui/icons-material/VerifiedUser';
import VpnKeyIcon from '@mui/icons-material/VpnKey';
import { apiUrl } from '../../config/api';
import { AwsAuthMethod, Connector, PermissionTier } from './ConnectorList';

export interface OnboardingConfig {
  callerArn: string | null;
  callerError: string | null;
  tesserakIdentifier: string;
  externalId: string;
  cfnQuickCreateAvailable: boolean;
  cfnTemplateS3Url: string | null;
  hostRoleEnabled: boolean;
  defaultRegion: string;
  oidcIssuerUrl?: string;
  oidcReady?: boolean;
  oidcLocalhostWarning?: boolean;
  oidcSubjectTemplate?: string;
  orgId?: string;
}

export interface ConnectorFormSubmission {
  authMethod: AwsAuthMethod;
  accessKey: string;
  secretKey: string;
  region: string;
  accountName: string;
  roleArn?: string;
  externalId?: string;
  accountId?: string;
  clusterRoleArn?: string;
  nodeRoleArn?: string;
  permissionTier?: PermissionTier;
}

interface ConnectorFormProps {
  onSubmit: (credentials: ConnectorFormSubmission) => Promise<void> | void;
  existingConnector?: Connector | null;
  onCancel?: () => void;
}

interface TestSuccessDetails {
  accountId?: string;
  roleArn?: string;
  clusterRoleArn?: string;
  nodeRoleArn?: string;
  credentialHint?: string;
}

interface AccountConflict {
  scope: 'same_workspace' | 'other_workspace' | null;
  message: string;
}

const ROLE_ARN_PATTERN =
  /^arn:aws(?:-[a-z-]+)?:iam::(\d{12}):role\/(?:[A-Za-z0-9+=,.@_-]+\/)*[A-Za-z0-9+=,.@_-]+$/;
const OIDC_PROVIDER_ARN_PATTERN =
  /^arn:aws[a-z-]*:iam::\d{12}:oidc-provider\/.+$/;
const ACCOUNT_ID_PATTERN = /^\d{12}$/;
const POLL_INTERVAL_MS = 5000;

const extractAccountIdFromArn = (arn?: string | null): string => {
  if (!arn) return '';
  const match = arn.trim().match(ROLE_ARN_PATTERN);
  return match ? match[1] : '';
};

const PERMISSION_TIER_OPTIONS: Array<{
  value: PermissionTier;
  label: string;
  summary: string;
}> = [
  {
    value: 'FullManagement',
    label: 'Full Management (Recommended)',
    summary:
      'EKS, VPC networking, S3/SQS/RDS/ElastiCache provisioning + dedicated EKS Cluster & Node roles (no S3 object reads).',
  },
  {
    value: 'EksAndNetworking',
    label: 'EKS & Networking Only',
    summary:
      'EKS cluster & node group lifecycle, EC2 VPC/subnets + dedicated EKS Cluster & Node roles.',
  },
  {
    value: 'ReadOnlyAudit',
    label: 'Read-Only Audit',
    summary:
      'ViewOnlyAccess + SecurityAudit for discovery, compliance guardrails, and Kubernetes read-only inspection.',
  },
];

const ConnectorForm: React.FC<ConnectorFormProps> = ({
  onSubmit,
  existingConnector = null,
  onCancel,
}) => {
  const isEditMode = Boolean(existingConnector);
  const initialAuthMethod: AwsAuthMethod = existingConnector
    ? existingConnector.authMethod || 'access_key'
    : 'oidc_role';

  const [authMethod, setAuthMethod] = useState<AwsAuthMethod>(initialAuthMethod);
  const [permissionTier, setPermissionTier] = useState<PermissionTier>(
    (existingConnector?.permissionTier as PermissionTier) || 'FullManagement'
  );
  const [accountId, setAccountId] = useState(
    existingConnector?.accountId || extractAccountIdFromArn(existingConnector?.roleArn) || ''
  );
  const [accountName, setAccountName] = useState(existingConnector?.accountName || '');
  const [region, setRegion] = useState(existingConnector?.region || 'us-east-1');
  const regionTouchedRef = useRef(Boolean(existingConnector?.region));

  const [accessKey, setAccessKey] = useState('');
  const [secretKey, setSecretKey] = useState('');

  const [customRoleArn, setCustomRoleArn] = useState(existingConnector?.roleArn || '');
  const [externalIdOverride, setExternalIdOverride] = useState('');
  const [existingOidcProviderArn, setExistingOidcProviderArn] = useState('');
  const [clusterRoleArn, setClusterRoleArn] = useState(existingConnector?.clusterRoleArn || '');
  const [nodeRoleArn, setNodeRoleArn] = useState(existingConnector?.nodeRoleArn || '');
  const [showOverrides, setShowOverrides] = useState(
    Boolean(existingConnector?.clusterRoleArn || existingConnector?.nodeRoleArn)
  );
  const companionTouchedRef = useRef({ cluster: false, node: false });

  const [onboardingConfig, setOnboardingConfig] = useState<OnboardingConfig | null>(null);
  const [loadingConfig, setLoadingConfig] = useState(true);
  const [configError, setConfigError] = useState('');

  const [testing, setTesting] = useState(false);
  const [submitting, setSubmitting] = useState(false);
  const submitLockRef = useRef(false);
  const [testStatus, setTestStatus] = useState<'none' | 'success' | 'error'>('none');
  const [errorMessage, setErrorMessage] = useState('');
  const [successDetails, setSuccessDetails] = useState<TestSuccessDetails | null>(null);
  // Set when the tested AWS account already backs another connector (global uniqueness).
  const [accountConflict, setAccountConflict] = useState<AccountConflict | null>(null);

  const [isPolling, setIsPolling] = useState(false);
  const [pollAttempts, setPollAttempts] = useState(0);
  const pollInFlightRef = useRef(false);

  const [copiedTarget, setCopiedTarget] = useState<string | null>(null);
  const [downloadingTemplate, setDownloadingTemplate] = useState(false);
  const [downloadingOidcBundle, setDownloadingOidcBundle] = useState(false);

  // Sync form state if existingConnector changes while mounted
  useEffect(() => {
    if (!existingConnector) return;
    setAuthMethod(existingConnector.authMethod || 'access_key');
    setPermissionTier((existingConnector.permissionTier as PermissionTier) || 'FullManagement');
    setAccountId(
      existingConnector.accountId || extractAccountIdFromArn(existingConnector.roleArn) || ''
    );
    setAccountName(existingConnector.accountName || '');
    setRegion(existingConnector.region || 'us-east-1');
    regionTouchedRef.current = Boolean(existingConnector.region);
    setCustomRoleArn(existingConnector.roleArn || '');
    setExternalIdOverride('');
    setExistingOidcProviderArn('');
    setClusterRoleArn(existingConnector.clusterRoleArn || '');
    setNodeRoleArn(existingConnector.nodeRoleArn || '');
    companionTouchedRef.current = { cluster: false, node: false };
    setShowOverrides(
      Boolean(existingConnector.clusterRoleArn || existingConnector.nodeRoleArn)
    );
    setAccessKey('');
    setSecretKey('');
    setTestStatus('none');
    setErrorMessage('');
    setSuccessDetails(null);
    setAccountConflict(null);
    setIsPolling(false);
  }, [existingConnector]);

  // Load onboarding configuration from backend
  useEffect(() => {
    let cancelled = false;
    const loadOnboardingConfig = async () => {
      setLoadingConfig(true);
      try {
        const res = await fetch(apiUrl('/api/connections/onboarding-config'), {
          headers: {
            'x-user-email': localStorage.getItem('currentUser') || '',
            Accept: 'application/json',
          },
        });
        const data = await res.json().catch(() => null);
        if (cancelled) return;

        if (!res.ok || !data || typeof data.tesserakIdentifier !== 'string') {
          if (!res.ok && data?.detail) {
            setConfigError(
              typeof data.detail === 'string'
                ? data.detail
                : data.detail?.message || 'Unable to load AWS role onboarding metadata.'
            );
          }
          return;
        }

        const cfg: OnboardingConfig = {
          callerArn: data.callerArn ?? null,
          callerError: data.callerError ?? null,
          tesserakIdentifier: data.tesserakIdentifier,
          externalId: data.externalId || '',
          cfnQuickCreateAvailable: Boolean(data.cfnQuickCreateAvailable),
          cfnTemplateS3Url: data.cfnTemplateS3Url ?? null,
          hostRoleEnabled: Boolean(data.hostRoleEnabled),
          defaultRegion: data.defaultRegion || 'us-east-1',
          oidcIssuerUrl: typeof data.oidcIssuerUrl === 'string' ? data.oidcIssuerUrl : '',
          oidcReady: Boolean(data.oidcReady),
          oidcLocalhostWarning: Boolean(data.oidcLocalhostWarning),
          oidcSubjectTemplate:
            typeof data.oidcSubjectTemplate === 'string'
              ? data.oidcSubjectTemplate
              : 'org:<orgId>:aws:<accountId>',
          orgId: typeof data.orgId === 'string' ? data.orgId : '',
        };
        setOnboardingConfig(cfg);
        setConfigError('');

        if (!regionTouchedRef.current && cfg.defaultRegion) {
          setRegion(cfg.defaultRegion);
        }

        // If editing a TesserakRole-<identifier> connector, align with computed role ARN
        if (existingConnector?.roleArn && cfg.tesserakIdentifier) {
          const acct =
            existingConnector.accountId || extractAccountIdFromArn(existingConnector.roleArn);
          const expectedStandardArn = acct
            ? `arn:aws:iam::${acct}:role/TesserakRole-${cfg.tesserakIdentifier}`
            : '';
          if (expectedStandardArn && existingConnector.roleArn.trim() === expectedStandardArn) {
            setCustomRoleArn('');
          } else if (existingConnector.roleArn.trim()) {
            setShowOverrides(true);
          }
        }
      } catch {
        if (!cancelled) {
          setConfigError('Unable to reach onboarding-config endpoint.');
        }
      } finally {
        if (!cancelled) {
          setLoadingConfig(false);
        }
      }
    };

    void loadOnboardingConfig();
    return () => {
      cancelled = true;
    };
  }, [existingConnector]);

  const cleanAccountId = accountId.trim();
  const isValidAccountId = ACCOUNT_ID_PATTERN.test(cleanAccountId);
  const tesserakIdentifier = onboardingConfig?.tesserakIdentifier || '';
  const computedRoleArn =
    isValidAccountId && tesserakIdentifier
      ? `arn:aws:iam::${cleanAccountId}:role/TesserakRole-${tesserakIdentifier}`
      : '';
  const effectiveRoleArn = customRoleArn.trim() || computedRoleArn;
  const isValidRoleArn = ROLE_ARN_PATTERN.test(effectiveRoleArn);
  const effectiveRegion = region.trim() || onboardingConfig?.defaultRegion || 'us-east-1';
  const effectiveExternalId =
    externalIdOverride.trim() || (authMethod === 'iam_role' ? onboardingConfig?.externalId || '' : '');
  const oidcIssuerUrl = (onboardingConfig?.oidcIssuerUrl || '').trim();
  const oidcSubjectAccountId =
    (customRoleArn.trim() ? extractAccountIdFromArn(customRoleArn.trim()) : '') ||
    (isValidAccountId ? cleanAccountId : '');
  const computedOidcSubject =
    onboardingConfig?.orgId && oidcSubjectAccountId
      ? `org:${onboardingConfig.orgId}:aws:${oidcSubjectAccountId}`
      : '';
  const oidcSubjectPreview =
    computedOidcSubject ||
    (onboardingConfig?.orgId
      ? `org:${onboardingConfig.orgId}:aws:<12-digit-account-id>`
      : onboardingConfig?.oidcSubjectTemplate || 'org:<orgId>:aws:<accountId>');
  const isValidExistingOidcProviderArn =
    !existingOidcProviderArn.trim() ||
    OIDC_PROVIDER_ARN_PATTERN.test(existingOidcProviderArn.trim());

  const buildAccountNameFallback = useCallback(
    (resolvedAcct?: string) => {
      if (accountName.trim()) return accountName.trim();
      if (authMethod === 'access_key') {
        return `AWS Account (${accessKey.trim().substring(0, 8)})`;
      }
      if (authMethod === 'host_role') {
        return resolvedAcct ? `AWS Host (${resolvedAcct})` : 'AWS Host Role';
      }
      const acct = resolvedAcct || cleanAccountId || extractAccountIdFromArn(effectiveRoleArn);
      return acct ? `AWS Account (${acct})` : 'AWS IAM Role';
    },
    [accountName, authMethod, accessKey, cleanAccountId, effectiveRoleArn]
  );

  const buildTestPayload = useCallback(() => {
    if (authMethod === 'access_key') {
      return {
        authMethod: 'access_key' as AwsAuthMethod,
        accessKey: accessKey.trim(),
        secretKey,
        region: effectiveRegion,
        type: 'aws',
        accountName: buildAccountNameFallback(),
      };
    }
    if (authMethod === 'host_role') {
      return {
        authMethod: 'host_role' as AwsAuthMethod,
        accessKey: '',
        secretKey: '',
        region: effectiveRegion,
        type: 'aws',
        accountName: buildAccountNameFallback(),
      };
    }
    return {
      authMethod,
      accessKey: '',
      secretKey: '',
      region: effectiveRegion,
      type: 'aws',
      accountName: buildAccountNameFallback(),
      roleArn: effectiveRoleArn,
      externalId: authMethod === 'iam_role' ? effectiveExternalId || undefined : undefined,
      accountId:
        (customRoleArn.trim() ? extractAccountIdFromArn(customRoleArn.trim()) : '') ||
        (isValidAccountId ? cleanAccountId : extractAccountIdFromArn(effectiveRoleArn)) ||
        undefined,
      clusterRoleArn: clusterRoleArn.trim() || undefined,
      nodeRoleArn: nodeRoleArn.trim() || undefined,
      permissionTier,
    };
  }, [
    authMethod,
    accessKey,
    secretKey,
    effectiveRegion,
    buildAccountNameFallback,
    customRoleArn,
    effectiveRoleArn,
    effectiveExternalId,
    isValidAccountId,
    cleanAccountId,
    clusterRoleArn,
    nodeRoleArn,
    permissionTier,
  ]);

  const executeConnectionTest = useCallback(
    async (silentOnFail: boolean = false): Promise<boolean> => {
      // connectionId lets the backend ignore this connector's own row when checking whether
      // the AWS account is already connected (one connector per AWS account is global).
      const query = existingConnector?.id ? `?connectionId=${encodeURIComponent(existingConnector.id)}` : '';
      const response = await fetch(apiUrl(`/api/connections/test${query}`), {
        method: 'POST',
        headers: {
          'Content-Type': 'application/json',
          'x-user-email': localStorage.getItem('currentUser') || '',
          Accept: 'application/json',
        },
        body: JSON.stringify(buildTestPayload()),
      });

      const data = await response.json().catch(() => ({}));
      if (!response.ok) {
        const errText =
          typeof data.detail === 'string'
            ? data.detail
            : data.detail?.error_description || data.detail?.message || 'Connection test failed';
        if (!silentOnFail) {
          throw new Error(errText);
        }
        return false;
      }

      setTestStatus('success');
      setErrorMessage('');
      setAccountConflict(
        data.alreadyConnected
          ? {
              scope: data.conflictScope || null,
              message: data.conflictMessage || 'This AWS account is already connected in Tesserak.',
            }
          : null
      );
      setSuccessDetails({
        accountId: data.accountId || undefined,
        roleArn: data.roleArn || undefined,
        clusterRoleArn: data.clusterRoleArn || undefined,
        nodeRoleArn: data.nodeRoleArn || undefined,
        credentialHint: data.credentialHint || undefined,
      });
      if (data.clusterRoleArn && (!clusterRoleArn.trim() || !companionTouchedRef.current.cluster)) {
        setClusterRoleArn(data.clusterRoleArn);
      } else if (!data.clusterRoleArn && !companionTouchedRef.current.cluster) {
        setClusterRoleArn('');
      }
      if (data.nodeRoleArn && (!nodeRoleArn.trim() || !companionTouchedRef.current.node)) {
        setNodeRoleArn(data.nodeRoleArn);
      } else if (!data.nodeRoleArn && !companionTouchedRef.current.node) {
        setNodeRoleArn('');
      }
      if (data.accountId && !accountId.trim()) {
        setAccountId(data.accountId);
      }
      return true;
    },
    [buildTestPayload, clusterRoleArn, nodeRoleArn, accountId, existingConnector]
  );

  // Live 5-second auto-polling for CloudFormation stack completion
  useEffect(() => {
    if (!isPolling) {
      return;
    }
    if ((authMethod !== 'iam_role' && authMethod !== 'oidc_role') || !isValidRoleArn) {
      setIsPolling(false);
      return;
    }

    let cancelled = false;
    const timer = setInterval(async () => {
      if (cancelled || pollInFlightRef.current) return;
      pollInFlightRef.current = true;
      setPollAttempts((prev) => prev + 1);
      try {
        const ok = await executeConnectionTest(true);
        if (ok && !cancelled) {
          setIsPolling(false);
        }
      } catch {
        // Expected while CloudFormation stack is still creating
      } finally {
        pollInFlightRef.current = false;
      }
    }, POLL_INTERVAL_MS);

    return () => {
      cancelled = true;
      clearInterval(timer);
    };
  }, [isPolling, authMethod, isValidRoleArn, executeConnectionTest]);

  const resetTestState = () => {
    setIsPolling(false);
    if (testStatus !== 'none') setTestStatus('none');
    if (errorMessage) setErrorMessage('');
    if (successDetails) setSuccessDetails(null);
    if (accountConflict) setAccountConflict(null);
  };

  const clearUntouchedCompanionRoles = () => {
    if (!companionTouchedRef.current.cluster) {
      setClusterRoleArn('');
    }
    if (!companionTouchedRef.current.node) {
      setNodeRoleArn('');
    }
  };

  const handleCopy = async (text: string, target: string) => {
    if (!text) return;
    try {
      if (navigator.clipboard && typeof navigator.clipboard.writeText === 'function') {
        await navigator.clipboard.writeText(text);
      }
      setCopiedTarget(target);
      setTimeout(() => {
        setCopiedTarget((curr) => (curr === target ? null : curr));
      }, 2000);
    } catch {
      // Clipboard API unavailable in non-HTTPS or JSDOM contexts
    }
  };

  const downloadCfnTemplate = async (): Promise<boolean> => {
    setDownloadingTemplate(true);
    setErrorMessage('');
    try {
      const res = await fetch(apiUrl('/api/connections/cloudformation-template'), {
        headers: {
          'x-user-email': localStorage.getItem('currentUser') || '',
        },
      });
      if (!res.ok) {
        const data = await res.json().catch(() => ({}));
        throw new Error(
          typeof data.detail === 'string'
            ? data.detail
            : 'Failed to download CloudFormation template'
        );
      }
      const yamlText = await res.text();
      const blob = new Blob([yamlText], { type: 'application/x-yaml' });
      const blobUrl = window.URL.createObjectURL(blob);
      const anchor = document.createElement('a');
      anchor.href = blobUrl;
      anchor.download = 'tesserak-aws-role.yml';
      document.body.appendChild(anchor);
      anchor.click();
      document.body.removeChild(anchor);
      setTimeout(() => {
        window.URL.revokeObjectURL(blobUrl);
      }, 1000);
      return true;
    } catch (err) {
      setErrorMessage(
        err instanceof Error ? err.message : 'Failed to download CloudFormation template'
      );
      return false;
    } finally {
      setDownloadingTemplate(false);
    }
  };

  const downloadOidcBundle = async (): Promise<boolean> => {
    setDownloadingOidcBundle(true);
    setErrorMessage('');
    try {
      const res = await fetch(apiUrl('/api/connections/oidc-bundle'), {
        headers: {
          'x-user-email': localStorage.getItem('currentUser') || '',
          Accept: 'application/json',
        },
      });
      if (!res.ok) {
        const data = await res.json().catch(() => ({}));
        throw new Error(
          typeof data.detail === 'string'
            ? data.detail
            : 'Failed to download OIDC discovery bundle'
        );
      }
      const bundleJson = await res.json();
      const blob = new Blob([JSON.stringify(bundleJson, null, 2)], {
        type: 'application/json',
      });
      const blobUrl = window.URL.createObjectURL(blob);
      const anchor = document.createElement('a');
      anchor.href = blobUrl;
      anchor.download = 'tesserak-oidc-bundle.json';
      document.body.appendChild(anchor);
      anchor.click();
      document.body.removeChild(anchor);
      setTimeout(() => {
        window.URL.revokeObjectURL(blobUrl);
      }, 1000);
      return true;
    } catch (err) {
      setErrorMessage(
        err instanceof Error ? err.message : 'Failed to download OIDC discovery bundle'
      );
      return false;
    } finally {
      setDownloadingOidcBundle(false);
    }
  };

  const handleLaunchCloudFormation = async () => {
    setErrorMessage('');
    const stackRegion = effectiveRegion;
    const stackIdentifier = tesserakIdentifier || 'workspace';

    if (onboardingConfig?.cfnQuickCreateAvailable && onboardingConfig?.cfnTemplateS3Url) {
      const params = new URLSearchParams({
        templateURL: onboardingConfig.cfnTemplateS3Url,
        stackName: `tesserak-iam-${stackIdentifier}`,
        param_TesserakIdentifier: stackIdentifier,
        param_TrustMode: authMethod === 'oidc_role' ? 'OIDC' : 'AssumeRole',
        param_PermissionTier: permissionTier,
      });
      if (authMethod === 'oidc_role') {
        if (oidcIssuerUrl.startsWith('https://')) {
          params.set('param_TesserakOidcIssuerUrl', oidcIssuerUrl);
        }
        if (computedOidcSubject) {
          params.set('param_TesserakOidcSubject', computedOidcSubject);
        }
        if (existingOidcProviderArn.trim() && isValidExistingOidcProviderArn) {
          params.set('param_ExistingOidcProviderArn', existingOidcProviderArn.trim());
        }
      } else {
        params.set('param_TesserakTrustedPrincipalArn', onboardingConfig.callerArn || '');
        params.set('param_ExternalId', onboardingConfig.externalId || '');
      }
      const consoleUrl = `https://${stackRegion}.console.aws.amazon.com/cloudformation/home?region=${encodeURIComponent(
        stackRegion
      )}#/stacks/create/review?${params.toString()}`;
      window.open(consoleUrl, '_blank', 'noopener,noreferrer');
    } else {
      const downloaded = await downloadCfnTemplate();
      if (!downloaded) return;
      const consoleUrl = `https://${stackRegion}.console.aws.amazon.com/cloudformation/home?region=${encodeURIComponent(
        stackRegion
      )}#/stacks/create/template`;
      window.open(consoleUrl, '_blank', 'noopener,noreferrer');
    }

    if (isValidAccountId && isValidRoleArn) {
      setTestStatus('none');
      setSuccessDetails(null);
      setAccountConflict(null);
      setPollAttempts(0);
      setIsPolling(true);
    } else if (isValidRoleArn && customRoleArn.trim()) {
      setTestStatus('none');
      setSuccessDetails(null);
      setAccountConflict(null);
      setPollAttempts(0);
      setIsPolling(true);
    }
  };

  const handleTest = async () => {
    setIsPolling(false);

    if (authMethod === 'access_key' && (!accessKey.trim() || !secretKey.trim())) {
      setErrorMessage('Please fill in all required fields');
      return;
    }
    if ((authMethod === 'iam_role' || authMethod === 'oidc_role') && !isValidRoleArn) {
      setErrorMessage(
        'Enter a valid 12-digit AWS Account ID (or a valid Custom IAM Role ARN) to test.'
      );
      return;
    }

    setTesting(true);
    setTestStatus('none');
    setErrorMessage('');

    try {
      await executeConnectionTest(false);
    } catch (error) {
      setTestStatus('error');
      setErrorMessage(error instanceof Error ? error.message : 'Connection test failed');
    } finally {
      setTesting(false);
    }
  };

  const credentialFieldsDirty = useMemo(() => {
    if (!existingConnector) return true;
    const initialMethod = existingConnector.authMethod || 'access_key';
    if (authMethod !== initialMethod) return true;
    if (authMethod === 'access_key') {
      return Boolean(accessKey.trim() || secretKey.trim());
    }
    if (authMethod === 'iam_role' || authMethod === 'oidc_role') {
      const initialRole = (existingConnector.roleArn || '').trim();
      return Boolean(effectiveRoleArn !== initialRole || externalIdOverride.trim());
    }
    return false;
  }, [
    existingConnector,
    authMethod,
    accessKey,
    secretKey,
    effectiveRoleArn,
    externalIdOverride,
  ]);

  const accessKeyInputIncomplete =
    authMethod === 'access_key' &&
    ((isEditMode && Boolean(accessKey.trim()) !== Boolean(secretKey.trim())) ||
      (!isEditMode && (!accessKey.trim() || !secretKey.trim())));

  const roleInputIncomplete =
    (authMethod === 'iam_role' || authMethod === 'oidc_role') && !isValidRoleArn;

  const canTest =
    !testing &&
    !submitting &&
    (authMethod === 'host_role' ||
      (authMethod === 'access_key' && Boolean(accessKey.trim() && secretKey.trim())) ||
      ((authMethod === 'iam_role' || authMethod === 'oidc_role') && isValidRoleArn));

  const canSubmit =
    !submitting &&
    !testing &&
    !accessKeyInputIncomplete &&
    !roleInputIncomplete &&
    (testStatus === 'success' || (isEditMode && !credentialFieldsDirty));

  const handleSubmit = async () => {
    if (!canSubmit || submitLockRef.current || submitting || testing) {
      return;
    }
    setIsPolling(false);
    submitLockRef.current = true;
    setSubmitting(true);
    setErrorMessage('');
    try {
      const resolvedAccountId =
        successDetails?.accountId ||
        (isValidAccountId ? cleanAccountId : extractAccountIdFromArn(effectiveRoleArn)) ||
        existingConnector?.accountId;

      const payload: ConnectorFormSubmission = {
        authMethod,
        accessKey: authMethod === 'access_key' ? accessKey.trim() : '',
        secretKey: authMethod === 'access_key' ? secretKey : '',
        region: effectiveRegion,
        accountName: buildAccountNameFallback(resolvedAccountId),
      };

      if (authMethod === 'iam_role' || authMethod === 'oidc_role') {
        payload.roleArn = effectiveRoleArn;
        const switchedToIamRole =
          isEditMode && (existingConnector?.authMethod || 'access_key') !== 'iam_role';
        if (authMethod === 'iam_role') {
          if (!isEditMode || switchedToIamRole) {
            if (effectiveExternalId) payload.externalId = effectiveExternalId;
          } else if (externalIdOverride.trim()) {
            payload.externalId = externalIdOverride.trim();
          }
        }
        if (resolvedAccountId) {
          payload.accountId = resolvedAccountId;
        }
        if (clusterRoleArn.trim()) {
          payload.clusterRoleArn = clusterRoleArn.trim();
        }
        if (nodeRoleArn.trim()) {
          payload.nodeRoleArn = nodeRoleArn.trim();
        }
        payload.permissionTier = permissionTier;
      } else if (authMethod === 'host_role' && resolvedAccountId) {
        payload.accountId = resolvedAccountId;
      }

      await onSubmit(payload);
    } catch (error: any) {
      setErrorMessage(error?.message || 'Failed to save AWS connection');
    } finally {
      submitLockRef.current = false;
      setSubmitting(false);
    }
  };

  const cliDeployCommand = useMemo(() => {
    const id = tesserakIdentifier || '<TESSERAK_ID>';
    if (authMethod === 'oidc_role') {
      const cleanExistingArn = existingOidcProviderArn.trim();
      const hasValidExistingArn = Boolean(cleanExistingArn && isValidExistingOidcProviderArn);
      const hasHttpsIssuer = oidcIssuerUrl.startsWith('https://');
      const subject =
        computedOidcSubject ||
        (onboardingConfig?.orgId
          ? `org:${onboardingConfig.orgId}:aws:<AWS_ACCOUNT_ID>`
          : 'org:<ORG_ID>:aws:<AWS_ACCOUNT_ID>');
      const lines = [
        'aws cloudformation deploy \\',
        '  --template-file tesserak-aws-role.yml \\',
        `  --stack-name tesserak-iam-${id} \\`,
        '  --capabilities CAPABILITY_NAMED_IAM \\',
        `  --region ${effectiveRegion} \\`,
        '  --parameter-overrides \\',
        `    TesserakIdentifier=${id} \\`,
        '    TrustMode=OIDC \\',
        `    PermissionTier=${permissionTier} \\`,
      ];
      if (hasHttpsIssuer) {
        lines.push(`    TesserakOidcIssuerUrl=${oidcIssuerUrl} \\`);
      } else if (!hasValidExistingArn) {
        lines.push('    TesserakOidcIssuerUrl=<YOUR_HTTPS_OIDC_ISSUER_URL> \\');
      }
      lines.push(`    TesserakOidcSubject=${subject}`);
      if (hasValidExistingArn) {
        lines[lines.length - 1] += ' \\';
        lines.push(`    ExistingOidcProviderArn=${cleanExistingArn}`);
      }
      return lines.join('\n');
    }

    const principal = onboardingConfig?.callerArn || '<TESSERAK_CALLER_ARN>';
    const ext = onboardingConfig?.externalId || '<EXTERNAL_ID>';
    return [
      'aws cloudformation deploy \\',
      '  --template-file tesserak-aws-role.yml \\',
      `  --stack-name tesserak-iam-${id} \\`,
      '  --capabilities CAPABILITY_NAMED_IAM \\',
      `  --region ${effectiveRegion} \\`,
      '  --parameter-overrides \\',
      `    TesserakIdentifier=${id} \\`,
      '    TrustMode=AssumeRole \\',
      `    PermissionTier=${permissionTier} \\`,
      `    TesserakTrustedPrincipalArn=${principal} \\`,
      `    ExternalId=${ext}`,
    ].join('\n');
  }, [
    authMethod,
    tesserakIdentifier,
    onboardingConfig,
    effectiveRegion,
    permissionTier,
    oidcIssuerUrl,
    computedOidcSubject,
    existingOidcProviderArn,
    isValidExistingOidcProviderArn,
  ]);

  const showHostRoleOption =
    Boolean(onboardingConfig?.hostRoleEnabled) || existingConnector?.authMethod === 'host_role';

  const selectedTierMeta =
    PERMISSION_TIER_OPTIONS.find((t) => t.value === permissionTier) || PERMISSION_TIER_OPTIONS[0];

  return (
    <Box sx={{ p: { xs: 1, sm: 2 }, width: '100%' }}>
      <Typography variant="h6" sx={{ fontWeight: 800, color: '#09090b' }} gutterBottom>
        {isEditMode ? 'Refresh / Edit AWS Connection' : 'Add AWS Connection'}
      </Typography>
      <Typography variant="body2" sx={{ color: '#475569', mb: 2 }}>
        Choose Keyless OIDC federation (recommended), a cross-account IAM Role (recommended), or
        direct IAM Access Keys. Every connection is verified live with AWS STS before saving.
      </Typography>

      {/* Authentication Method Selector */}
      <Typography
        variant="caption"
        sx={{ display: 'block', fontWeight: 700, color: '#334155', mb: 0.75, textTransform: 'uppercase', letterSpacing: '0.04em' }}
      >
        Authentication Method
      </Typography>
      <ToggleButtonGroup
        exclusive
        fullWidth
        value={authMethod}
        onChange={(_, next: AwsAuthMethod | null) => {
          if (!next) return;
          setIsPolling(false);
          setAuthMethod(next);
          clearUntouchedCompanionRoles();
          setTestStatus('none');
          setErrorMessage('');
          setSuccessDetails(null);
          setAccountConflict(null);
        }}
        aria-label="AWS Authentication Method"
        sx={{
          mb: 2.5,
          display: 'flex',
          flexWrap: 'wrap',
          gap: 1,
          '& .MuiToggleButton-root': {
            flex: '1 1 160px',
            textTransform: 'none',
            borderRadius: '10px !important',
            border: '1px solid rgba(15, 23, 42, 0.16) !important',
            py: 1.25,
            px: 1.5,
            justifyContent: 'flex-start',
            textAlign: 'left',
            color: '#09090b',
            '&.Mui-selected': {
              bgcolor: '#eff6ff',
              borderColor: '#2563eb !important',
              color: '#1d4ed8',
              boxShadow: '0 0 0 1px rgba(37, 99, 235, 0.25)',
            },
          },
        }}
      >
        <ToggleButton value="oidc_role">
          <Box sx={{ display: 'flex', alignItems: 'center', gap: 1 }}>
            <VerifiedUserIcon fontSize="small" />
            <Box>
              <Typography variant="body2" sx={{ fontWeight: 700, lineHeight: 1.2 }}>
                OIDC Keyless (Recommended)
              </Typography>
              <Typography variant="caption" sx={{ color: '#475569', display: 'block' }}>
                Web Identity Federation
              </Typography>
            </Box>
          </Box>
        </ToggleButton>

        <ToggleButton value="iam_role">
          <Box sx={{ display: 'flex', alignItems: 'center', gap: 1 }}>
            <SecurityIcon fontSize="small" />
            <Box>
              <Typography variant="body2" sx={{ fontWeight: 700, lineHeight: 1.2 }}>
                IAM Role (Recommended)
              </Typography>
              <Typography variant="caption" sx={{ color: '#475569', display: 'block' }}>
                CloudFormation cross-account STS
              </Typography>
            </Box>
          </Box>
        </ToggleButton>

        <ToggleButton value="access_key">
          <Box sx={{ display: 'flex', alignItems: 'center', gap: 1 }}>
            <VpnKeyIcon fontSize="small" />
            <Box>
              <Typography variant="body2" sx={{ fontWeight: 700, lineHeight: 1.2 }}>
                Access Keys (Direct)
              </Typography>
              <Typography variant="caption" sx={{ color: '#475569', display: 'block' }}>
                IAM Access Key &amp; Secret Key
              </Typography>
            </Box>
          </Box>
        </ToggleButton>

        {showHostRoleOption && (
          <ToggleButton value="host_role">
            <Box sx={{ display: 'flex', alignItems: 'center', gap: 1 }}>
              <DnsIcon fontSize="small" />
              <Box>
                <Typography variant="body2" sx={{ fontWeight: 700, lineHeight: 1.2 }}>
                  Host / EC2 Instance Profile
                </Typography>
                <Typography variant="caption" sx={{ color: '#475569', display: 'block' }}>
                  Ambient backend host role
                </Typography>
              </Box>
            </Box>
          </ToggleButton>
        )}
      </ToggleButtonGroup>

      {/* Common Account Name + Region / Account ID */}
      {(authMethod === 'iam_role' || authMethod === 'oidc_role') && (
        <Stack spacing={2}>
          {configError && (
            <Alert severity="warning">
              {configError} You can still enter a Custom Role ARN under advanced overrides or switch
              to Access Keys.
            </Alert>
          )}

          {authMethod === 'iam_role' && onboardingConfig?.callerError && !onboardingConfig?.callerArn && (
            <Alert severity="warning">
              Tesserak control-plane AssumeRole identity is not configured:{' '}
              {onboardingConfig.callerError}
            </Alert>
          )}

          <Box
            sx={{
              display: 'grid',
              gridTemplateColumns: { xs: '1fr', sm: '1fr 1fr' },
              gap: 2,
            }}
          >
            <TextField
              fullWidth
              required={!customRoleArn.trim()}
              label="AWS Account ID"
              placeholder="123456789012"
              value={accountId}
              onChange={(e) => {
                setAccountId(e.target.value.replace(/[^\d]/g, '').slice(0, 12));
                clearUntouchedCompanionRoles();
                resetTestState();
              }}
              error={Boolean(cleanAccountId) && !isValidAccountId && !customRoleArn.trim()}
              helperText={
                Boolean(cleanAccountId) && !isValidAccountId && !customRoleArn.trim()
                  ? 'Must be a 12-digit AWS Account ID'
                  : '12-digit target AWS account ID'
              }
              size="small"
            />

            <FormControl fullWidth size="small">
              <InputLabel id="permission-tier-select-label">Permission Tier</InputLabel>
              <Select
                labelId="permission-tier-select-label"
                label="Permission Tier"
                value={permissionTier}
                onChange={(e) => {
                  setPermissionTier(e.target.value as PermissionTier);
                  resetTestState();
                }}
              >
                {PERMISSION_TIER_OPTIONS.map((opt) => (
                  <MenuItem key={opt.value} value={opt.value}>
                    {opt.label}
                  </MenuItem>
                ))}
              </Select>
              <FormHelperText>{selectedTierMeta.summary}</FormHelperText>
            </FormControl>

            <TextField
              fullWidth
              label="Account Name (Optional)"
              placeholder="e.g. Prod EKS Account"
              value={accountName}
              onChange={(e) => setAccountName(e.target.value)}
              size="small"
            />

            <TextField
              fullWidth
              label="AWS Region"
              value={region}
              onChange={(e) => {
                regionTouchedRef.current = true;
                setRegion(e.target.value);
              }}
              helperText={`Default: ${onboardingConfig?.defaultRegion || 'us-east-1'}`}
              size="small"
            />
          </Box>

          {/* Guided CloudFormation Panel */}
          {(authMethod === 'iam_role' || authMethod === 'oidc_role') && (
            <Paper
              variant="outlined"
              sx={{
                p: 2,
                borderRadius: 2,
                bgcolor: '#f8fafc',
                borderColor: 'rgba(15, 23, 42, 0.14)',
              }}
            >
              <Box
                sx={{
                  display: 'flex',
                  justifyContent: 'space-between',
                  alignItems: 'center',
                  flexWrap: 'wrap',
                  gap: 1,
                  mb: 1,
                }}
              >
                <Typography variant="subtitle2" sx={{ fontWeight: 800, color: '#09090b' }}>
                  {authMethod === 'oidc_role'
                    ? 'How it works — Guided OIDC Keyless Setup'
                    : 'How it works — Guided IAM Role Setup'}
                </Typography>
                {loadingConfig ? (
                  <CircularProgress size={16} />
                ) : (
                  tesserakIdentifier && (
                    <Chip
                      size="small"
                      label={`ID: ${tesserakIdentifier}`}
                      sx={{ bgcolor: '#09090b', color: '#ffffff', fontFamily: 'monospace', fontWeight: 600 }}
                    />
                  )
                )}
              </Box>

              {authMethod === 'oidc_role' ? (
                <Stack spacing={0.6} sx={{ mb: 2, color: '#334155' }}>
                  <Typography variant="caption">
                    1. Enter your 12-digit AWS Account ID and pick the least-privilege Permission Tier.
                  </Typography>
                  <Typography variant="caption">
                    2. Launch the IAM-only CloudFormation stack with <code>TrustMode=OIDC</code> (registers Tesserak&apos;s OIDC Provider and creates{' '}
                    <code>TesserakRole-{tesserakIdentifier || '<id>'}</code>
                    {permissionTier !== 'ReadOnlyAudit'
                      ? ' plus dedicated EKS Cluster & Node roles'
                      : ''}
                    ).
                  </Typography>
                  <Typography variant="caption">
                    3. Tesserak automatically verifies STS Web Identity federation every 5 seconds and mints short-lived RS256 tokens with no static AWS credentials.
                  </Typography>
                </Stack>
              ) : (
                <Stack spacing={0.6} sx={{ mb: 2, color: '#334155' }}>
                  <Typography variant="caption">
                    1. Enter your 12-digit AWS Account ID and pick the least-privilege Permission Tier.
                  </Typography>
                  <Typography variant="caption">
                    2. Launch the IAM-only CloudFormation stack in AWS (creates{' '}
                    <code>TesserakRole-{tesserakIdentifier || '<id>'}</code>
                    {permissionTier !== 'ReadOnlyAudit'
                      ? ' plus dedicated EKS Cluster & Node roles'
                      : ''}
                    ).
                  </Typography>
                  <Typography variant="caption">
                    3. Tesserak automatically detects the role every 5 seconds once the stack completes.
                  </Typography>
                </Stack>
              )}

              {authMethod === 'oidc_role' && onboardingConfig?.oidcLocalhostWarning && (
                <Alert severity="warning" sx={{ mb: 2 }}>
                  <Typography variant="body2" sx={{ fontWeight: 700 }}>
                    Public HTTPS OIDC Issuer Required for AWS IAM
                  </Typography>
                  <Typography variant="caption" sx={{ display: 'block', mt: 0.25 }}>
                    Current OIDC issuer <code>{oidcIssuerUrl || 'http://localhost:8000'}</code> is
                    not publicly reachable over HTTPS. Download the static OIDC bundle below, host{' '}
                    <code>/.well-known/openid-configuration</code> and{' '}
                    <code>/.well-known/jwks.json</code> on Amazon S3 + CloudFront (HTTPS), and
                    configure <code>TESSERAK_OIDC_ISSUER_URL</code>.
                  </Typography>
                </Alert>
              )}

              {authMethod === 'oidc_role' && (
                <Stack spacing={1.25} sx={{ mb: 2 }}>
                  <Box
                    sx={{
                      p: 1.25,
                      borderRadius: 1.5,
                      bgcolor: '#ffffff',
                      border: '1px solid rgba(15, 23, 42, 0.12)',
                    }}
                  >
                    <Box sx={{ display: 'flex', justifyContent: 'space-between', alignItems: 'center', gap: 1 }}>
                      <Box sx={{ minWidth: 0 }}>
                        <Typography variant="caption" sx={{ color: '#475569', fontWeight: 700 }}>
                          OIDC Issuer URL
                        </Typography>
                        <Typography
                          variant="caption"
                          sx={{
                            display: 'block',
                            fontFamily: 'monospace',
                            color: '#09090b',
                            wordBreak: 'break-all',
                          }}
                        >
                          {oidcIssuerUrl || 'http://localhost:8000'}
                        </Typography>
                      </Box>
                      <Tooltip title={copiedTarget === 'oidcIssuer' ? 'Copied!' : 'Copy OIDC Issuer URL'}>
                        <IconButton
                          size="small"
                          aria-label="Copy OIDC Issuer URL"
                          onClick={() =>
                            handleCopy(oidcIssuerUrl || 'http://localhost:8000', 'oidcIssuer')
                          }
                        >
                          {copiedTarget === 'oidcIssuer' ? (
                            <CheckIcon fontSize="small" color="success" />
                          ) : (
                            <ContentCopyIcon fontSize="small" />
                          )}
                        </IconButton>
                      </Tooltip>
                    </Box>
                  </Box>

                  <Box
                    sx={{
                      p: 1.25,
                      borderRadius: 1.5,
                      bgcolor: '#ffffff',
                      border: '1px solid rgba(15, 23, 42, 0.12)',
                    }}
                  >
                    <Box sx={{ display: 'flex', justifyContent: 'space-between', alignItems: 'center', gap: 1 }}>
                      <Box sx={{ minWidth: 0 }}>
                        <Typography variant="caption" sx={{ color: '#475569', fontWeight: 700 }}>
                          OIDC Subject (<code>sub</code>) Claim
                        </Typography>
                        <Typography
                          variant="caption"
                          sx={{
                            display: 'block',
                            fontFamily: 'monospace',
                            color: computedOidcSubject ? '#09090b' : '#64748b',
                            wordBreak: 'break-all',
                          }}
                        >
                          {oidcSubjectPreview}
                        </Typography>
                      </Box>
                      <Tooltip
                        title={
                          copiedTarget === 'oidcSubject'
                            ? 'Copied!'
                            : computedOidcSubject
                            ? 'Copy OIDC Subject'
                            : 'Requires 12-digit account number'
                        }
                      >
                        <span>
                          <IconButton
                            size="small"
                            aria-label="Copy OIDC Subject"
                            disabled={!computedOidcSubject}
                            onClick={() => handleCopy(computedOidcSubject, 'oidcSubject')}
                          >
                            {copiedTarget === 'oidcSubject' ? (
                              <CheckIcon fontSize="small" color="success" />
                            ) : (
                              <ContentCopyIcon fontSize="small" />
                            )}
                          </IconButton>
                        </span>
                      </Tooltip>
                    </Box>
                  </Box>
                </Stack>
              )}

              {/* Expected Role ARN + External ID / OIDC Bundle */}
              {effectiveRoleArn && (
                <Box
                  sx={{
                    mb: 2,
                    p: 1.25,
                    borderRadius: 1.5,
                    bgcolor: '#ffffff',
                    border: '1px solid rgba(15, 23, 42, 0.12)',
                  }}
                >
                  <Box sx={{ display: 'flex', justifyContent: 'space-between', alignItems: 'center', gap: 1 }}>
                    <Box sx={{ minWidth: 0 }}>
                      <Typography variant="caption" sx={{ color: '#475569', fontWeight: 700 }}>
                        Target IAM Role ARN
                      </Typography>
                      <Typography
                        variant="caption"
                        sx={{
                          display: 'block',
                          fontFamily: 'monospace',
                          color: '#09090b',
                          wordBreak: 'break-all',
                        }}
                      >
                        {effectiveRoleArn}
                      </Typography>
                    </Box>
                    <Tooltip title={copiedTarget === 'roleArn' ? 'Copied!' : 'Copy Role ARN'}>
                      <IconButton
                        size="small"
                        aria-label="Copy Role ARN"
                        onClick={() => handleCopy(effectiveRoleArn, 'roleArn')}
                      >
                        {copiedTarget === 'roleArn' ? (
                          <CheckIcon fontSize="small" color="success" />
                        ) : (
                          <ContentCopyIcon fontSize="small" />
                        )}
                      </IconButton>
                    </Tooltip>
                  </Box>
                </Box>
              )}

              {/* Action Buttons: Launch CloudFormation Stack & Download YAML / OIDC Bundle */}
              <Box sx={{ display: 'flex', flexWrap: 'wrap', gap: 1.25, alignItems: 'center', mb: 2 }}>
                <Button
                  variant="contained"
                  size="small"
                  startIcon={
                    downloadingTemplate ? (
                      <CircularProgress size={14} color="inherit" />
                    ) : (
                      <LaunchIcon fontSize="small" />
                    )
                  }
                  disabled={
                    downloadingTemplate ||
                    !tesserakIdentifier ||
                    (authMethod === 'oidc_role' && !isValidExistingOidcProviderArn)
                  }
                  onClick={handleLaunchCloudFormation}
                >
                  Launch CloudFormation Stack
                </Button>

                <Button
                  variant="outlined"
                  size="small"
                  startIcon={<DownloadIcon fontSize="small" />}
                  disabled={downloadingTemplate}
                  onClick={downloadCfnTemplate}
                  sx={{ borderColor: 'rgba(15, 23, 42, 0.25)', color: '#09090b' }}
                >
                  Download Template (.yml)
                </Button>

                {authMethod === 'oidc_role' && (
                  <Button
                    variant="outlined"
                    size="small"
                    startIcon={
                      downloadingOidcBundle ? (
                        <CircularProgress size={14} />
                      ) : (
                        <DownloadIcon fontSize="small" />
                      )
                    }
                    disabled={downloadingOidcBundle}
                    onClick={downloadOidcBundle}
                    sx={{
                      borderColor: onboardingConfig?.oidcLocalhostWarning
                        ? '#d97706'
                        : 'rgba(15, 23, 42, 0.25)',
                      color: onboardingConfig?.oidcLocalhostWarning ? '#92400e' : '#09090b',
                    }}
                  >
                    Download Static OIDC Bundle (.json)
                  </Button>
                )}

                {authMethod === 'iam_role' && onboardingConfig?.externalId && (
                  <Chip
                    size="small"
                    variant="outlined"
                    label={`ExternalId: ${onboardingConfig.externalId}`}
                    onClick={() => handleCopy(onboardingConfig.externalId, 'externalId')}
                    onDelete={() => handleCopy(onboardingConfig.externalId, 'externalId')}
                    deleteIcon={
                      copiedTarget === 'externalId' ? (
                        <CheckIcon fontSize="small" />
                      ) : (
                        <ContentCopyIcon fontSize="small" />
                      )
                    }
                    sx={{ fontFamily: 'monospace', borderColor: 'rgba(15, 23, 42, 0.2)' }}
                  />
                )}

                {authMethod === 'oidc_role' && (
                  <Chip
                    size="small"
                    variant="outlined"
                    label="aud: sts.amazonaws.com"
                    sx={{ fontFamily: 'monospace', borderColor: 'rgba(15, 23, 42, 0.2)' }}
                  />
                )}
              </Box>

              {/* Copyable AWS CLI deploy command */}
              <Box
                sx={{
                  p: 1.25,
                  borderRadius: 1.5,
                  bgcolor: '#09090b',
                  color: '#f8fafc',
                }}
              >
                <Box
                  sx={{
                    display: 'flex',
                    justifyContent: 'space-between',
                    alignItems: 'center',
                    mb: 0.75,
                  }}
                >
                  <Typography variant="caption" sx={{ color: '#94a3b8', fontWeight: 700 }}>
                    Or deploy via AWS CLI:
                  </Typography>
                  <Button
                    size="small"
                    onClick={() => handleCopy(cliDeployCommand, 'cli')}
                    startIcon={
                      copiedTarget === 'cli' ? (
                        <CheckIcon fontSize="small" />
                      ) : (
                        <ContentCopyIcon fontSize="small" />
                      )
                    }
                    sx={{ color: '#60a5fa', minWidth: 0, py: 0.25, fontSize: '0.75rem' }}
                  >
                    {copiedTarget === 'cli' ? 'Copied' : 'Copy CLI'}
                  </Button>
                </Box>
                <Box
                  component="pre"
                  sx={{
                    m: 0,
                    fontSize: '0.72rem',
                    lineHeight: 1.45,
                    fontFamily: 'monospace',
                    overflowX: 'auto',
                    whiteSpace: 'pre-wrap',
                    wordBreak: 'break-word',
                  }}
                >
                  {cliDeployCommand}
                </Box>
              </Box>
            </Paper>
          )}

          {/* Live 5-second Auto-Polling Banner */}
          {isPolling && (
            <Alert
              severity="info"
              icon={<CircularProgress size={18} color="primary" />}
              action={
                <Button
                  size="small"
                  color="inherit"
                  startIcon={<StopIcon fontSize="small" />}
                  onClick={() => setIsPolling(false)}
                >
                  Stop
                </Button>
              }
            >
              <Typography variant="body2" sx={{ fontWeight: 700 }}>
                Waiting for CloudFormation stack in AWS Console...
              </Typography>
              <Typography variant="caption" sx={{ color: '#475569' }}>
                Auto-checking role assumption every 5 seconds
                {pollAttempts > 0 ? ` (check #${pollAttempts})` : ''}.
              </Typography>
            </Alert>
          )}

          {/* Collapsible Custom Role ARN / Companion Role Overrides */}
          <Box>
            <Button
              size="small"
              onClick={() => setShowOverrides((v) => !v)}
              endIcon={showOverrides ? <ExpandLessIcon /> : <ExpandMoreIcon />}
              sx={{ color: '#334155', px: 0.5 }}
            >
              Custom Role ARN &amp; Companion Role Overrides
            </Button>
            <Collapse in={showOverrides}>
              <Stack spacing={1.75} sx={{ mt: 1.25 }}>
                <TextField
                  fullWidth
                  size="small"
                  label="Custom Role ARN (Optional Override)"
                  placeholder="arn:aws:iam::123456789012:role/MyCustomTesserakRole"
                  value={customRoleArn}
                  onChange={(e) => {
                    setCustomRoleArn(e.target.value);
                    clearUntouchedCompanionRoles();
                    resetTestState();
                  }}
                  error={Boolean(customRoleArn.trim()) && !ROLE_ARN_PATTERN.test(customRoleArn.trim())}
                  helperText="Leave blank to use the CloudFormation-managed TesserakRole."
                />
                {authMethod === 'iam_role' && (
                  <TextField
                    fullWidth
                    size="small"
                    label="External ID Override (Optional)"
                    placeholder={
                      existingConnector?.hasExternalId
                        ? 'Preserved (encrypted) — enter value to override'
                        : onboardingConfig?.externalId || 'tsrk-...'
                    }
                    value={externalIdOverride}
                    onChange={(e) => {
                      setExternalIdOverride(e.target.value);
                      resetTestState();
                    }}
                  />
                )}
                {authMethod === 'oidc_role' && (
                  <TextField
                    fullWidth
                    size="small"
                    label="Existing OIDC Provider ARN (Optional)"
                    placeholder="arn:aws:iam::123456789012:oidc-provider/tesserak.example.com"
                    value={existingOidcProviderArn}
                    onChange={(e) => {
                      setExistingOidcProviderArn(e.target.value);
                      resetTestState();
                    }}
                    error={!isValidExistingOidcProviderArn}
                    helperText={
                      !isValidExistingOidcProviderArn
                        ? 'Must be a valid IAM OIDC provider ARN (arn:aws:iam::<accountId>:oidc-provider/...)'
                        : 'Leave blank to let CloudFormation create the IAM OIDC Provider automatically.'
                    }
                  />
                )}
                <Box
                  sx={{
                    display: 'grid',
                    gridTemplateColumns: { xs: '1fr', sm: '1fr 1fr' },
                    gap: 1.5,
                  }}
                >
                  <TextField
                    fullWidth
                    size="small"
                    label="EKS Cluster Role ARN (Optional)"
                    placeholder="Auto-discovered from TesserakEKSClusterRole-*"
                    value={clusterRoleArn}
                    onChange={(e) => {
                      companionTouchedRef.current.cluster = true;
                      setClusterRoleArn(e.target.value);
                    }}
                  />
                  <TextField
                    fullWidth
                    size="small"
                    label="EKS Node Group Role ARN (Optional)"
                    placeholder="Auto-discovered from TesserakEKSNodeGroupRole-*"
                    value={nodeRoleArn}
                    onChange={(e) => {
                      companionTouchedRef.current.node = true;
                      setNodeRoleArn(e.target.value);
                    }}
                  />
                </Box>
              </Stack>
            </Collapse>
          </Box>
        </Stack>
      )}

      {/* Access Keys (Direct) Form — NO Session Token field */}
      {authMethod === 'access_key' && (
        <Box sx={{ maxWidth: 460 }}>
          {isEditMode && existingConnector?.authMethod === 'access_key' && (
            <Alert severity="info" sx={{ mb: 1.5 }}>
              Existing key: <code>{existingConnector.accessKeyMasked || existingConnector.accessKey}</code>
              . Leave Access Key and Secret Key blank to update only Account Name or Region, or
              enter both to rotate keys.
            </Alert>
          )}

          <TextField
            fullWidth
            label="Account Name (Optional)"
            value={accountName}
            onChange={(e) => setAccountName(e.target.value)}
            margin="normal"
          />

          <TextField
            fullWidth
            required={!isEditMode}
            label="AWS Access Key"
            value={accessKey}
            onChange={(e) => {
              setAccessKey(e.target.value);
              resetTestState();
            }}
            margin="normal"
          />

          <TextField
            fullWidth
            required={!isEditMode}
            label="AWS Secret Key"
            type="password"
            value={secretKey}
            onChange={(e) => {
              setSecretKey(e.target.value);
              resetTestState();
            }}
            margin="normal"
          />

          <TextField
            fullWidth
            label="AWS Region"
            value={region}
            onChange={(e) => {
              regionTouchedRef.current = true;
              setRegion(e.target.value);
            }}
            margin="normal"
            helperText="Optional - will use us-east-1 if not specified"
          />
        </Box>
      )}

      {/* Host / EC2 Instance Profile Form */}
      {authMethod === 'host_role' && (
        <Stack spacing={2} sx={{ maxWidth: 480 }}>
          <Alert severity="info">
            Uses the IAM Role / EC2 Instance Profile attached to the Tesserak backend runtime
            without storing static AWS keys.
          </Alert>
          <TextField
            fullWidth
            label="Account Name (Optional)"
            placeholder="e.g. Host AWS Account"
            value={accountName}
            onChange={(e) => setAccountName(e.target.value)}
            size="small"
          />
          <TextField
            fullWidth
            label="AWS Region"
            value={region}
            onChange={(e) => {
              regionTouchedRef.current = true;
              setRegion(e.target.value);
            }}
            size="small"
          />
        </Stack>
      )}

      {errorMessage && (
        <Alert severity="error" sx={{ mt: 2 }}>
          {errorMessage}
        </Alert>
      )}

      {accountConflict && (
        <Alert severity="warning" sx={{ mt: 2 }}>
          <Typography variant="body2" sx={{ fontWeight: 700 }}>
            AWS account already connected
          </Typography>
          <Typography variant="caption" sx={{ display: 'block' }}>
            {accountConflict.message}
          </Typography>
          <Typography variant="caption" sx={{ display: 'block' }}>
            Saving will fail until the existing connector is edited or removed.
          </Typography>
        </Alert>
      )}

      {testStatus === 'success' && (
        <Alert severity="success" sx={{ mt: 2 }}>
          <Typography variant="body2" sx={{ fontWeight: 700 }}>
            Connected successfully!
          </Typography>
          {successDetails?.accountId && (
            <Typography variant="caption" sx={{ display: 'block' }}>
              Verified AWS Account: <strong>{successDetails.accountId}</strong>
              {successDetails.clusterRoleArn || successDetails.nodeRoleArn
                ? ' · EKS companion roles discovered'
                : ''}
            </Typography>
          )}
        </Alert>
      )}

      <Divider sx={{ my: 2.5 }} />

      <Box sx={{ display: 'flex', justifyContent: 'space-between', alignItems: 'center', flexWrap: 'wrap', gap: 1.5 }}>
        <Box sx={{ display: 'flex', gap: 1.5, flexWrap: 'wrap' }}>
          <Button variant="outlined" onClick={handleTest} disabled={!canTest}>
            {testing ? <CircularProgress size={20} /> : 'Test Connection'}
          </Button>

          <Button variant="contained" onClick={handleSubmit} disabled={!canSubmit}>
            {submitting ? (
              <>
                <CircularProgress size={18} color="inherit" sx={{ mr: 1 }} />
                Saving...
              </>
            ) : isEditMode ? (
              'Save Changes'
            ) : (
              'Submit'
            )}
          </Button>
        </Box>

        {onCancel && (
          <Button onClick={onCancel} disabled={submitting} sx={{ color: '#475569' }}>
            Cancel
          </Button>
        )}
      </Box>
    </Box>
  );
};

export default ConnectorForm;
