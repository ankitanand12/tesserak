import React, { useEffect, useState } from 'react';
import {
  Alert,
  Box,
  Button,
  Chip,
  Container,
  Dialog,
  DialogActions,
  DialogContent,
  DialogTitle,
  Divider,
  Grid,
  IconButton,
  InputAdornment,
  Link,
  Tab,
  Tabs,
  TextField,
  ToggleButton,
  ToggleButtonGroup,
  Typography,
} from '@mui/material';
import { styled } from '@mui/material/styles';
import {
  Business as BusinessIcon,
  GitHub as GitHubIcon,
  Google as GoogleIcon,
  Key as KeyIcon,
  MarkEmailRead as MarkEmailReadIcon,
  Person as PersonIcon,
  Visibility,
  VisibilityOff,
} from '@mui/icons-material';
import { useLocation, useNavigate } from 'react-router-dom';
import { Perspective3DCard } from '../Perspective3DCard';
import { useTesserakAuth } from '../../auth/AuthContext';
import { apiUrl, getApiDisplayOrigin } from '../../config/api';
import type { AccountType } from '../../types/user';

// Cobalt system tokens (frontend/src/styles/tokens.css is the source of truth)
const cobalt = {
  paper: '#f8fbfe',
  paper2: '#eff3f8',
  paper3: '#e3e8ef',
  ink: '#111825',
  ink2: '#363e49',
  muted: '#5d646e',
  rule: '#dadee4',
  rule2: '#c2c8cf',
  graphite: '#121823',
  graphite2: '#1e2532',
  graphiteInk: '#e3e8ee',
  graphiteMuted: '#939ca9',
  accent: '#0462d3',
  accent2: '#75b4ff',
  accentWash: '#e3f0ff',
  accentDeep: '#0040bb',
  keyFaceHack: '#fcfdff',
  error: '#be2323',
  success: '#21763c',
  warning: '#c47d04',
  display: '"Familjen Grotesk", system-ui, sans-serif',
  mono: '"JetBrains Mono", ui-monospace, monospace',
};

interface AuthPageProps {
  onLogin?: (email: string) => void;
  onSuccessToast?: (message: string) => void;
}

const generateSixDigitOtp = (): string => {
  const cryptoObj = globalThis.crypto;
  if (!cryptoObj?.getRandomValues) {
    throw new Error('Secure random generator is unavailable.');
  }
  const range = 900000;
  const maxUnbiased = Math.floor(0x100000000 / range) * range;
  const buf = new Uint32Array(1);
  let value = 0;
  do {
    cryptoObj.getRandomValues(buf);
    value = buf[0];
  } while (value >= maxUnbiased);
  return String(100000 + (value % range));
};

interface PendingEmailVerification {
  email: string;
  accountType: AccountType;
  organization: string;
  deliveryMode: 'smtp' | 'dev-preview' | 'local-offline';
  devOtp?: string;
  message: string;
  offlineProfile?: {
    email: string;
    password: string;
    firstName: string;
    lastName: string;
    accountType: AccountType;
    organization: string;
  };
}

// The one primary key on the page: solid cobalt on a real bottom edge.
const AuthButton = styled(Button)({
  borderRadius: 6,
  padding: '11px 22px',
  textTransform: 'none',
  fontSize: '0.95rem',
  fontWeight: 500,
  fontFamily: '"Familjen Grotesk", system-ui, sans-serif',
  boxShadow: 'none',
  transition:
    'transform 120ms cubic-bezier(0.16, 1, 0.3, 1), box-shadow 120ms cubic-bezier(0.16, 1, 0.3, 1), background-color 120ms ease',
  '&.MuiButton-contained': {
    background: '#0462d3',
    color: '#f8fbfe',
    border: '1px solid #003d98',
    boxShadow:
      '0 3px 0 0 #003d98, 0 6px 8px -4px rgba(0, 64, 187, 0.45), inset 0 1px 0 rgba(255, 255, 255, 0.22)',
    '&:hover': {
      background: '#0462d3',
      transform: 'translateY(-1px)',
    },
    '&:active': {
      transform: 'translateY(2px)',
      boxShadow: 'inset 0 1px 2px rgba(9, 30, 66, 0.35)',
    },
  },
});

export const AuthPage: React.FC<AuthPageProps> = ({ onLogin, onSuccessToast }) => {
  const {
    isAuth0Configured,
    authError,
    loginWithLocal,
    loginWithAuth0,
    simulateAuth0Sso,
  } = useTesserakAuth();

  const location = useLocation();
  const navigate = useNavigate();

  const [tab, setTab] = useState(() =>
    location.pathname === '/register' || location.pathname === '/signup' ? 1 : 0
  );
  const [accountType, setAccountType] = useState<AccountType>('individual');
  const [email, setEmail] = useState('');
  const [password, setPassword] = useState('');
  const [firstName, setFirstName] = useState('');
  const [lastName, setLastName] = useState('');
  const [organization, setOrganization] = useState('');
  const [showPassword, setShowPassword] = useState(false);
  const [submitting, setSubmitting] = useState(false);
  const [error, setError] = useState('');
  const [notice, setNotice] = useState('');
  const [pendingVerification, setPendingVerification] =
    useState<PendingEmailVerification | null>(null);
  const [otpCode, setOtpCode] = useState('');
  const [ssoDialogOpen, setSsoDialogOpen] = useState(false);
  const [ssoEmail, setSsoEmail] = useState('platform.lead@company.io');
  const [ssoProviderLabel, setSsoProviderLabel] = useState('Auth0 Enterprise SSO');

  const resetAuthForm = () => {
    setEmail('');
    setPassword('');
    setFirstName('');
    setLastName('');
    setOrganization('');
    setShowPassword(false);
    setOtpCode('');
    setPendingVerification(null);
    setError('');
    setNotice('');
  };

  useEffect(() => {
    if (location.pathname === '/register' || location.pathname === '/signup') {
      setTab((prev) => {
        if (prev !== 1) {
          resetAuthForm();
        }
        return 1;
      });
    } else if (location.pathname === '/login') {
      setTab((prev) => {
        if (prev !== 0) {
          resetAuthForm();
        }
        return 0;
      });
    }
  }, [location.pathname]);

  useEffect(() => {
    document.title = tab === 1 ? 'Create Account | Tesserak' : 'Sign In | Tesserak';
  }, [tab]);

  const completeLocalLogin = (
    userEmail: string,
    token?: string,
    profile?: {
      firstName?: string;
      lastName?: string;
      accountType?: AccountType;
      organization?: string;
    },
    successMessage?: string
  ) => {
    loginWithLocal(userEmail, { token, profile });
    if (onLogin && onLogin !== loginWithLocal) {
      onLogin(userEmail);
    }
    if (successMessage) {
      onSuccessToast?.(successMessage);
    }
  };

  const handleSubmit = async (e: React.FormEvent) => {
    e.preventDefault();
    setError('');
    setNotice('');
    const trimmedEmail = email.trim().toLowerCase();

    if (!trimmedEmail || !password) {
      setError('Please enter your email and password.');
      return;
    }

    if (tab === 1) {
      if (!firstName.trim() || !lastName.trim()) {
        setError('Please enter your first and last name.');
        return;
      }
      if (accountType === 'organization' && !organization.trim()) {
        setError('Please enter your organization name.');
        return;
      }
      if (password.length < 6) {
        setError('Password must be at least 6 characters.');
        return;
      }
    }

    setSubmitting(true);
    const users = JSON.parse(localStorage.getItem('users') || '{}');

    try {
      if (tab === 0) {
        const res = await fetch(apiUrl('/api/auth/email/login'), {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ email: trimmedEmail, password }),
        });

        if (res.ok) {
          const data = await res.json();
          const orgLabel =
            data.user.accountType === 'organization' && data.user.organization
              ? ` · ${data.user.organization}`
              : '';
          completeLocalLogin(
            data.user.email,
            data.token,
            data.user,
            `Signed in as ${data.user.email}${orgLabel}.`
          );
          return;
        }

        const errData = await res.json().catch(() => ({}));
        setError(errData.detail || 'Invalid email or password.');
        return;
      }

      const resolvedOrg =
        accountType === 'organization' ? organization.trim() : 'Individual Workspace';
      const res = await fetch(apiUrl('/api/auth/email/register'), {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({
          email: trimmedEmail,
          password,
          firstName: firstName.trim(),
          lastName: lastName.trim(),
          accountType,
          organization: resolvedOrg,
        }),
      });
      const data = await res.json().catch(() => ({}));
      if (!res.ok) {
        setError(data.detail || 'Unable to create account.');
        return;
      }
      if (data.verificationRequired) {
        setPendingVerification({
          email: data.email || trimmedEmail,
          accountType: data.accountType || accountType,
          organization: data.organization || resolvedOrg,
          deliveryMode: data.deliveryMode || 'dev-preview',
          devOtp: data.devOtp,
          message:
            data.message || `Verification code sent to ${trimmedEmail}. Enter the 6-digit OTP below.`,
        });
        setOtpCode('');
        setNotice(
          data.message || `Verification code generated for ${trimmedEmail}.`
        );
        return;
      }
      if (data.user) {
        const createdMsg =
          data.user.accountType === 'organization'
            ? `Organization account created for ${data.user.organization}.`
            : `Individual account created for ${data.user.email}.`;
        completeLocalLogin(data.user.email, data.token, data.user, createdMsg);
      }
    } catch {
      // Offline fallback when Auth0 is unconfigured and backend isn't reachable
      if (!isAuth0Configured) {
        if (tab === 0) {
          if (users[trimmedEmail] && users[trimmedEmail].password !== password) {
            setError('Incorrect password for this account.');
            return;
          }
          if (!users[trimmedEmail]) {
            users[trimmedEmail] = {
              email: trimmedEmail,
              password,
              firstName: trimmedEmail.split('@')[0],
              lastName: 'User',
              accountType: 'individual',
              organization: 'Individual Workspace',
            };
            localStorage.setItem('users', JSON.stringify(users));
          }
          completeLocalLogin(
            trimmedEmail,
            undefined,
            users[trimmedEmail],
            `Signed in as ${trimmedEmail}.`
          );
          return;
        }
        const resolvedOrg =
          accountType === 'organization' ? organization.trim() : 'Individual Workspace';
        let localOtp: string;
        try {
          localOtp = generateSixDigitOtp();
        } catch (otpErr) {
          setError(
            otpErr instanceof Error
              ? otpErr.message
              : 'Unable to generate secure verification code.'
          );
          return;
        }
        setPendingVerification({
          email: trimmedEmail,
          accountType,
          organization: resolvedOrg,
          deliveryMode: 'local-offline',
          devOtp: localOtp,
          message:
            'Backend offline preview: enter the 6-digit verification code below to finish creating your account.',
          offlineProfile: {
            email: trimmedEmail,
            password,
            firstName: firstName.trim(),
            lastName: lastName.trim(),
            accountType,
            organization: resolvedOrg,
          },
        });
        setOtpCode('');
        setNotice(`Verification code generated for ${trimmedEmail}.`);
        return;
      }
      setError(
        `Unable to reach backend authentication service (${getApiDisplayOrigin()}).`
      );
    } finally {
      setSubmitting(false);
    }
  };

  const handleVerifyOtp = async (e: React.FormEvent) => {
    e.preventDefault();
    if (!pendingVerification) return;
    setError('');
    setNotice('');
    const cleanOtp = otpCode.replace(/\s+/g, '');
    if (!/^\d{6}$/.test(cleanOtp)) {
      setError('Enter the 6-digit verification code.');
      return;
    }

    setSubmitting(true);
    try {
      if (
        pendingVerification.deliveryMode === 'local-offline' &&
        pendingVerification.offlineProfile
      ) {
        if (cleanOtp !== pendingVerification.devOtp) {
          setError('Invalid verification code. Check the 6-digit code shown above.');
          return;
        }
        const profile = pendingVerification.offlineProfile;
        const users = JSON.parse(localStorage.getItem('users') || '{}');
        users[profile.email] = profile;
        localStorage.setItem('users', JSON.stringify(users));
        const createdMsg =
          profile.accountType === 'organization'
            ? `Organization account verified and created for ${profile.organization}.`
            : `Individual account verified and created for ${profile.email}.`;
        completeLocalLogin(profile.email, undefined, profile, createdMsg);
        return;
      }

      const res = await fetch(apiUrl('/api/auth/email/verify-otp'), {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ email: pendingVerification.email, otp: cleanOtp }),
      });
      const data = await res.json().catch(() => ({}));
      if (!res.ok) {
        setError(data.detail || 'Invalid or expired verification code.');
        return;
      }
      const createdMsg =
        data.message ||
        (data.user?.accountType === 'organization'
          ? `Organization account verified and created for ${data.user.organization}.`
          : `Individual account verified and created for ${data.user?.email || pendingVerification.email}.`);
      setNotice(createdMsg);
      completeLocalLogin(data.user.email, data.token, data.user, createdMsg);
    } catch {
      setError(
        `Unable to reach backend verification endpoint (${getApiDisplayOrigin()}).`
      );
    } finally {
      setSubmitting(false);
    }
  };

  const handleResendOtp = async () => {
    if (!pendingVerification) return;
    setError('');
    setNotice('');
    setSubmitting(true);
    try {
      if (pendingVerification.deliveryMode === 'local-offline') {
        const nextOtp = generateSixDigitOtp();
        setPendingVerification({
          ...pendingVerification,
          devOtp: nextOtp,
        });
        setOtpCode('');
        setNotice(`New verification code generated for ${pendingVerification.email}.`);
        return;
      }

      const res = await fetch(apiUrl('/api/auth/email/resend-otp'), {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ email: pendingVerification.email }),
      });
      const data = await res.json().catch(() => ({}));
      if (!res.ok) {
        setError(data.detail || 'Unable to resend verification code.');
        return;
      }
      setPendingVerification({
        ...pendingVerification,
        deliveryMode: data.deliveryMode || pendingVerification.deliveryMode,
        devOtp: data.devOtp,
        message: data.message || pendingVerification.message,
      });
      setOtpCode('');
      setNotice(data.message || `New verification code issued for ${pendingVerification.email}.`);
    } catch {
      setError(
        `Unable to reach backend resend OTP endpoint (${getApiDisplayOrigin()}).`
      );
    } finally {
      setSubmitting(false);
    }
  };

  const handleAuth0Trigger = async (
    label: string,
    options?: { connection?: string; screen_hint?: 'signup' | 'login' }
  ) => {
    setError('');
    if (isAuth0Configured) {
      try {
        await loginWithAuth0(options);
      } catch (err: any) {
        setError(err?.message || 'Unable to redirect to Auth0 Universal Login.');
      }
      return;
    }
    setSsoProviderLabel(label);
    setSsoDialogOpen(true);
  };

  const handleDemoSsoSignIn = (e: React.FormEvent) => {
    e.preventDefault();
    const clean = ssoEmail.trim().toLowerCase();
    if (!clean) return;
    simulateAuth0Sso(clean, ssoProviderLabel);
    setSsoDialogOpen(false);
  };

  return (
    <Box
      sx={{
        minHeight: '100vh',
        display: 'flex',
        alignItems: 'center',
        background: cobalt.paper,
        position: 'relative',
        overflow: 'hidden',
        py: 4,
      }}
    >
      <Container maxWidth="lg">
        <Grid container spacing={4} alignItems="center">
          {/* Left: the field ground — dot grid on the 8x16 cell, one graphite card */}
          <Grid item xs={12} md={6}>
            <Box
              className="field-ground field-ground--dense cut-panel"
              sx={{
                bgcolor: cobalt.paper,
                color: cobalt.ink,
                p: { xs: 3.5, md: 5 },
                border: `1px solid ${cobalt.rule}`,
                minHeight: { md: 560 },
                display: 'flex',
                flexDirection: 'column',
              }}
            >
              <Box sx={{ position: 'relative', zIndex: 1 }}>
                <Typography
                  component="h1"
                  variant="h3"
                  sx={{ fontWeight: 600, color: cobalt.ink, letterSpacing: '-0.028em', lineHeight: 1.1 }}
                >
                  Tesse<Box component="span" sx={{ color: cobalt.accent }}>rak</Box>
                </Typography>
                <Typography variant="caption" sx={{ color: cobalt.muted, fontWeight: 500 }}>
                  EKS Cluster Manager
                </Typography>
              </Box>

              <Typography
                variant="h5"
                sx={{ fontWeight: 500, mt: 3, mb: 1.25, color: cobalt.ink, position: 'relative', zIndex: 1 }}
              >
                Multi-dimensional Cloud &amp; Kubernetes Control Plane
              </Typography>
              <Typography
                variant="body2"
                sx={{ color: cobalt.ink2, mb: 3, lineHeight: 1.65, maxWidth: '52ch', position: 'relative', zIndex: 1 }}
              >
                Provision AWS EKS clusters, self-service RDS/Redis cloud resources, CI/CD preview pipelines, and policy guardrails with enterprise Auth0 SSO or email workspace access.
              </Typography>

              <Box
                sx={{
                  mt: 'auto',
                  position: 'relative',
                  zIndex: 1,
                  bgcolor: cobalt.graphite,
                  color: cobalt.graphiteInk,
                  borderRadius: 'var(--radius-card)',
                  p: 2.5,
                  overflow: 'hidden',
                }}
              >
                <Typography
                  variant="caption"
                  sx={{ display: 'block', fontFamily: cobalt.mono, color: cobalt.accent2, fontSize: '0.78rem' }}
                >
                  $ aws eks update-kubeconfig --name prod-eks-core
                </Typography>
                <Typography
                  variant="subtitle1"
                  sx={{ fontWeight: 500, fontFamily: cobalt.display, mt: 0.75, color: cobalt.graphiteInk }}
                >
                  cluster/prod-eks-core synced to Tesserak state
                </Typography>
                <Typography variant="caption" sx={{ display: 'block', color: cobalt.graphiteMuted, mt: 0.5 }}>
                  Kubernetes version 1.31 · managed nodes · drift watch on
                </Typography>
              </Box>
            </Box>
          </Grid>

          {/* Right Auth0 SSO & Email Credential Card */}
          <Grid item xs={12} md={6}>
            <Perspective3DCard flattenOnFocus sx={{ p: { xs: 3, sm: 4.5 } }}>
              <Box sx={{ display: 'flex', justifyContent: 'space-between', alignItems: 'center', mb: 2, gap: 1, flexWrap: 'wrap' }}>
                <Box>
                  <Typography variant="h5" sx={{ fontWeight: 500, color: cobalt.ink }}>
                    {tab === 0 ? 'Sign in to Workspace' : 'Create Platform Account'}
                  </Typography>
                  <Typography variant="caption" sx={{ color: '#475569' }}>
                    Auth0 SSO &amp; Individual / Organization Email Access
                  </Typography>
                </Box>
                <Chip
                  size="small"
                  label={isAuth0Configured ? 'Auth0 Connected' : 'Auth0 Ready (Dev Mode)'}
                  sx={{
                    fontWeight: 500,
                    bgcolor: isAuth0Configured ? cobalt.accentWash : cobalt.graphite,
                    color: isAuth0Configured ? cobalt.accentDeep : cobalt.graphiteInk,
                    border: isAuth0Configured ? `1px solid ${cobalt.accent}` : 'none',
                  }}
                />
              </Box>

              {(error || authError) && (
                <Alert severity="error" sx={{ mb: 2, borderRadius: 2 }}>
                  {error || authError}
                  {/connection.*(not enabled|disabled|not found)/i.test(error || authError || '') && (
                    <Typography variant="caption" sx={{ display: 'block', mt: 0.5 }}>
                      Enable this social connection in Auth0 Dashboard &rarr; Authentication &rarr; Social (e.g., GitHub / Google) and toggle on your Tesserak SPA application.
                    </Typography>
                  )}
                </Alert>
              )}
              {notice && (
                <Alert severity="success" sx={{ mb: 2, borderRadius: 2 }}>
                  {notice}
                </Alert>
              )}

              {/* Auth0 SSO Action Buttons */}
              <Box sx={{ display: 'flex', flexDirection: 'column', gap: 1.25, mb: 2.5 }}>
                <AuthButton
                  fullWidth
                  variant="contained"
                  startIcon={<KeyIcon />}
                  onClick={() =>
                    handleAuth0Trigger('Auth0 Universal Login', {
                      screen_hint: tab === 1 ? 'signup' : 'login',
                    })
                  }
                >
                  Continue with Auth0 SSO
                </AuthButton>

                <Box
                  sx={{
                    display: 'grid',
                    gap: 1.25,
                    gridTemplateColumns: {
                      xs: '1fr',
                      sm: 'repeat(3, minmax(0, 1fr))',
                      md: 'repeat(2, minmax(0, 1fr))',
                      lg: 'repeat(3, minmax(0, 1fr))',
                    },
                  }}
                >
                  <Button
                    fullWidth
                    variant="outlined"
                    startIcon={<GoogleIcon />}
                    onClick={() =>
                      handleAuth0Trigger('Google Workspace (Auth0)', {
                        connection: 'google-oauth2',
                      })
                    }
                    sx={{
                      py: 1,
                      px: 1.25,
                      borderRadius: '6px',
                      borderColor: cobalt.rule2,
                      color: cobalt.ink,
                      fontWeight: 500,
                      textTransform: 'none',
                      whiteSpace: 'nowrap',
                      '&:hover': { borderColor: cobalt.accent, bgcolor: cobalt.accentWash },
                    }}
                  >
                    Google SSO
                  </Button>
                  <Button
                    fullWidth
                    variant="outlined"
                    startIcon={<GitHubIcon />}
                    onClick={() =>
                      handleAuth0Trigger('GitHub (Auth0)', {
                        connection: 'github',
                      })
                    }
                    sx={{
                      py: 1,
                      px: 1.25,
                      borderRadius: '6px',
                      borderColor: cobalt.rule2,
                      color: cobalt.ink,
                      fontWeight: 500,
                      textTransform: 'none',
                      whiteSpace: 'nowrap',
                      '&:hover': { borderColor: cobalt.accent, bgcolor: cobalt.accentWash },
                    }}
                  >
                    GitHub SSO
                  </Button>
                  <Button
                    fullWidth
                    variant="outlined"
                    startIcon={<BusinessIcon />}
                    onClick={() => handleAuth0Trigger('Enterprise SAML / Okta')}
                    sx={{
                      py: 1,
                      px: 1.25,
                      gridColumn: { md: '1 / -1', lg: 'auto' },
                      borderRadius: '6px',
                      borderColor: cobalt.rule2,
                      color: cobalt.ink,
                      fontWeight: 500,
                      textTransform: 'none',
                      whiteSpace: 'nowrap',
                      '&:hover': { borderColor: cobalt.accent, bgcolor: cobalt.accentWash },
                    }}
                  >
                    Enterprise SAML
                  </Button>
                </Box>
              </Box>

              <Divider sx={{ my: 2 }}>
                <Typography variant="caption" sx={{ color: cobalt.muted, fontWeight: 500 }}>
                  or email &amp; password access
                </Typography>
              </Divider>

              <Tabs
                value={tab}
                onChange={(_, v) => {
                  if (v !== tab) {
                    setTab(v);
                    resetAuthForm();
                    navigate(v === 1 ? '/register' : '/login');
                  }
                }}
                variant="fullWidth"
                sx={{ mb: 2.25 }}
              >
                <Tab label="Sign In" sx={{ fontWeight: 500, textTransform: 'none' }} />
                <Tab label="Create Account" sx={{ fontWeight: 500, textTransform: 'none' }} />
              </Tabs>

              {tab === 1 && pendingVerification ? (
                <Box
                  component="form"
                  key="verify-otp-form"
                  onSubmit={handleVerifyOtp}
                  sx={{ display: 'flex', flexDirection: 'column', gap: 1.75 }}
                >
                  <Box
                    sx={{
                      p: 2,
                      borderRadius: 2,
                      bgcolor: cobalt.paper2,
                      border: '1px solid rgba(4, 98, 211, 0.3)',
                    }}
                  >
                    <Box sx={{ display: 'flex', alignItems: 'center', justifyContent: 'space-between', gap: 1, flexWrap: 'wrap', mb: 0.75 }}>
                      <Box sx={{ display: 'flex', alignItems: 'center', gap: 0.75 }}>
                        <MarkEmailReadIcon fontSize="small" sx={{ color: cobalt.accent }} />
                        <Typography variant="subtitle2" sx={{ fontWeight: 500, color: cobalt.ink }}>
                          Verify Email Address
                        </Typography>
                      </Box>
                      <Chip
                        size="small"
                        label={
                          pendingVerification.accountType === 'organization'
                            ? `Organization · ${pendingVerification.organization}`
                            : 'Individual Account'
                        }
                        sx={{
                          fontWeight: 500,
                          bgcolor: cobalt.accentWash,
                          color: cobalt.accentDeep,
                          border: `1px solid ${cobalt.accent}`,
                        }}
                      />
                    </Box>
                    <Typography variant="caption" sx={{ color: cobalt.ink2, display: 'block' }}>
                      Enter the 6-digit verification OTP for <strong>{pendingVerification.email}</strong>
                    </Typography>
                  </Box>

                  {pendingVerification.deliveryMode !== 'smtp' && pendingVerification.devOtp && (
                    <Alert
                      severity="info"
                      sx={{ borderRadius: 2, alignItems: 'center' }}
                      action={
                        <Button
                          size="small"
                          variant="outlined"
                          onClick={() => setOtpCode(pendingVerification.devOtp || '')}
                          sx={{ fontWeight: 500, textTransform: 'none', whiteSpace: 'nowrap' }}
                        >
                          Use Code
                        </Button>
                      }
                    >
                      <Typography variant="caption" sx={{ display: 'block', color: cobalt.ink }}>
                        Local dev preview OTP:{' '}
                        <Box component="strong" sx={{ fontFamily: cobalt.mono, fontSize: '0.95rem', letterSpacing: 1 }}>
                          {pendingVerification.devOtp}
                        </Box>
                      </Typography>
                    </Alert>
                  )}

                  <TextField
                    label="Verification Code (6-digit OTP)"
                    placeholder="Enter 6-digit code"
                    size="small"
                    value={otpCode}
                    onChange={(e) => setOtpCode(e.target.value.replace(/\D/g, '').slice(0, 6))}
                    inputProps={{ maxLength: 6, inputMode: 'numeric', pattern: '[0-9]*' }}
                    autoComplete="one-time-code"
                    required
                    fullWidth
                  />

                  <Button
                    type="submit"
                    variant="contained"
                    disabled={submitting}
                    fullWidth
                    sx={{
                      mt: 0.5,
                      py: 1.15,
                      borderRadius: '6px',
                      fontWeight: 500,
                      textTransform: 'none',
                    }}
                  >
                    {submitting ? 'Verifying OTP...' : 'Verify Email & Create Account'}
                  </Button>

                  <Box sx={{ display: 'flex', justifyContent: 'space-between', gap: 1, flexWrap: 'wrap' }}>
                    <Button
                      type="button"
                      size="small"
                      disabled={submitting}
                      onClick={handleResendOtp}
                      sx={{ textTransform: 'none', fontWeight: 500 }}
                    >
                      Resend Code
                    </Button>
                    <Button
                      type="button"
                      size="small"
                      disabled={submitting}
                      onClick={() => {
                        setPendingVerification(null);
                        setOtpCode('');
                        setError('');
                        setNotice('');
                      }}
                      sx={{ textTransform: 'none', fontWeight: 500, color: cobalt.ink2 }}
                    >
                      Edit Registration Details
                    </Button>
                  </Box>
                </Box>
              ) : (
              <Box
                component="form"
                key={tab === 0 ? 'signin-form' : 'signup-form'}
                autoComplete="off"
                onSubmit={handleSubmit}
                sx={{ display: 'flex', flexDirection: 'column', gap: 1.75 }}
              >
                {tab === 1 && (
                  <>
                    <Box>
                      <Typography variant="caption" sx={{ color: cobalt.ink2, fontWeight: 500, display: 'block', mb: 0.75 }}>
                        Account Type
                      </Typography>
                      <ToggleButtonGroup
                        exclusive
                        fullWidth
                        size="small"
                        value={accountType}
                        onChange={(_, val: AccountType | null) => {
                          if (val && val !== accountType) {
                            setAccountType(val);
                            setOrganization('');
                            setError('');
                            setNotice('');
                          }
                        }}
                        aria-label="Account type"
                        sx={{
                          '& .MuiToggleButton-root': {
                            textTransform: 'none',
                            fontWeight: 500,
                            color: cobalt.ink2,
                            gap: 0.75,
                          },
                          '& .MuiToggleButton-root.Mui-selected': {
                            bgcolor: cobalt.keyFaceHack,
                            color: cobalt.ink,
                            '&:hover': { bgcolor: cobalt.keyFaceHack },
                          },
                        }}
                      >
                        <ToggleButton value="individual" aria-label="Individual account">
                          <PersonIcon fontSize="small" />
                          Individual
                        </ToggleButton>
                        <ToggleButton value="organization" aria-label="Organization account">
                          <BusinessIcon fontSize="small" />
                          Organization
                        </ToggleButton>
                      </ToggleButtonGroup>
                    </Box>

                    <Grid container spacing={1.5}>
                      <Grid item xs={6}>
                        <TextField
                          label="First Name"
                          size="small"
                          value={firstName}
                          onChange={(e) => setFirstName(e.target.value)}
                          autoComplete="given-name"
                          required
                          fullWidth
                        />
                      </Grid>
                      <Grid item xs={6}>
                        <TextField
                          label="Last Name"
                          size="small"
                          value={lastName}
                          onChange={(e) => setLastName(e.target.value)}
                          autoComplete="family-name"
                          required
                          fullWidth
                        />
                      </Grid>
                    </Grid>

                    {accountType === 'organization' && (
                      <TextField
                        label="Organization Name"
                        placeholder="e.g. Acme Cloud Platform"
                        size="small"
                        value={organization}
                        onChange={(e) => setOrganization(e.target.value)}
                        autoComplete="organization"
                        required
                        fullWidth
                      />
                    )}
                  </>
                )}

                <TextField
                  label={tab === 1 && accountType === 'organization' ? 'Work Email' : 'Email Address'}
                  type="email"
                  size="small"
                  value={email}
                  onChange={(e) => setEmail(e.target.value)}
                  autoComplete={tab === 0 ? 'username' : 'off'}
                  required
                  fullWidth
                />

                <TextField
                  label="Password"
                  type={showPassword ? 'text' : 'password'}
                  size="small"
                  value={password}
                  onChange={(e) => setPassword(e.target.value)}
                  autoComplete={tab === 0 ? 'current-password' : 'new-password'}
                  helperText={tab === 1 ? 'Minimum 6 characters' : undefined}
                  required
                  fullWidth
                  InputProps={{
                    endAdornment: (
                      <InputAdornment position="end">
                        <IconButton
                          size="small"
                          aria-label={showPassword ? 'Hide password' : 'Show password'}
                          onClick={() => setShowPassword(!showPassword)}
                        >
                          {showPassword ? <VisibilityOff fontSize="small" /> : <Visibility fontSize="small" />}
                        </IconButton>
                      </InputAdornment>
                    ),
                  }}
                />

                <Button
                  type="submit"
                  variant="outlined"
                  disabled={submitting}
                  fullWidth
                  sx={{
                    mt: 0.5,
                    py: 1.15,
                    borderRadius: '6px',
                    borderColor: cobalt.rule2,
                    color: cobalt.ink,
                    fontWeight: 500,
                    '&:hover': {
                      bgcolor: cobalt.paper2,
                      color: cobalt.accentDeep,
                      borderColor: cobalt.accent,
                    },
                  }}
                >
                  {tab === 0
                    ? submitting
                      ? 'Signing In...'
                      : 'Sign In with Email'
                    : submitting
                    ? 'Sending Verification OTP...'
                    : accountType === 'organization'
                    ? 'Create Organization Account'
                    : 'Create Individual Account'}
                </Button>
              </Box>
              )}

              {!isAuth0Configured && (
                <Typography variant="caption" sx={{ display: 'block', mt: 2, color: '#64748b', textAlign: 'center' }}>
                  To enable live Auth0 redirects, copy <code>frontend/.env.example</code> to{' '}
                  <code>frontend/.env</code> or{' '}
                  <Link
                    component="button"
                    type="button"
                    onClick={() => handleAuth0Trigger('Auth0 Universal Login')}
                    sx={{ color: cobalt.accent, fontWeight: 500 }}
                  >
                    test SSO in Dev Mode
                  </Link>
                  .
                </Typography>
              )}
            </Perspective3DCard>
          </Grid>
        </Grid>
      </Container>

      {/* Auth0 Configuration / Dev SSO Preview Modal */}
      <Dialog
        open={ssoDialogOpen}
        onClose={() => setSsoDialogOpen(false)}
        maxWidth="sm"
        fullWidth
        PaperProps={{
          sx: {
            bgcolor: '#ffffff',
            backgroundImage: 'none',
            borderRadius: '16px',
            overflow: 'hidden',
            boxShadow: '0 28px 64px rgba(18, 24, 35, 0.35)',
          },
        }}
        sx={{
          '& .MuiBackdrop-root': {
            backgroundColor: 'rgba(18, 24, 35, 0.55)',
            backdropFilter: 'blur(4px)',
          },
        }}
      >
        <form onSubmit={handleDemoSsoSignIn}>
          <DialogTitle
            sx={{
              bgcolor: cobalt.graphite2,
              color: cobalt.graphiteInk,
              fontFamily: cobalt.display,
              fontWeight: 500,
              fontSize: '1.05rem',
              letterSpacing: '-0.01em',
            }}
          >
            {ssoProviderLabel} — Auth0 Tenant Configuration
          </DialogTitle>
          <DialogContent sx={{ bgcolor: '#ffffff', pt: '20px !important', display: 'flex', flexDirection: 'column', gap: 2 }}>
            <Alert severity="info">
              Live Auth0 redirect requires <strong>REACT_APP_AUTH0_DOMAIN</strong> and{' '}
              <strong>REACT_APP_AUTH0_CLIENT_ID</strong> in <code>frontend/.env</code> (callback URL:{' '}
              <code>{window.location.origin}</code>).
            </Alert>
            <Typography variant="body2" sx={{ color: '#334155' }}>
              You can test the full SSO experience right now in Dev Fallback mode by entering your corporate email below:
            </Typography>
            <TextField
              label="SSO Work Email"
              type="email"
              value={ssoEmail}
              onChange={(e) => setSsoEmail(e.target.value)}
              required
              fullWidth
            />
          </DialogContent>
          <DialogActions sx={{ px: 3, pb: 2.5 }}>
            <Button onClick={() => setSsoDialogOpen(false)} sx={{ color: '#475569' }}>
              Close
            </Button>
            <Button type="submit" variant="contained">
              Continue as SSO User (Dev Fallback)
            </Button>
          </DialogActions>
        </form>
      </Dialog>
    </Box>
  );
};
