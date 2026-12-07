import React, { useEffect, useLayoutEffect, useRef, useState } from 'react';
import {
  Alert,
  AppBar,
  Avatar,
  Box,
  Button,
  Chip,
  CircularProgress,
  CssBaseline,
  Dialog,
  DialogActions,
  DialogContent,
  DialogTitle,
  Divider,
  Drawer,
  IconButton,
  List,
  ListItem,
  ListItemButton,
  ListItemIcon,
  ListItemText,
  Menu,
  MenuItem,
  Snackbar,
  TextField,
  Toolbar,
  Tooltip,
  Typography,
  ThemeProvider,
  createTheme,
} from '@mui/material';
import {
  AccountTree as PipelineIcon,
  Add as AddIcon,
  Business as BusinessIcon,
  Cable as CableIcon,
  Check as CheckIcon,
  CloudQueue as CloudQueueIcon,
  Dashboard as DashboardIcon,
  Dns as ResourceBrowserIcon,
  GppGood as GuardrailIcon,
  KeyboardArrowDown as ArrowDownIcon,
  Logout as LogoutIcon,
  Menu as MenuIcon,
  Person as PersonIcon,
  Settings as SettingsIcon,
  Star as StarIcon,
  StarBorder as StarBorderIcon,
  Storage as StorageIcon,
} from '@mui/icons-material';
import {
  BrowserRouter as Router,
  Routes,
  Route,
  useLocation,
  useNavigate,
} from 'react-router-dom';
import {
  POST_LOGIN_REDIRECT_KEY,
  TesserakAuthProvider,
  consumePostLoginRedirect,
  useTesserakAuth,
} from './auth/AuthContext';
import { AuthPage } from './components/Auth/AuthPage';
import { TesserakLogo } from './components/TesserakLogo';
import Dashboard from './pages/Dashboard';
import Clusters from './pages/Clusters';
import CreateCluster from './pages/CreateCluster';
import Profile from './pages/Profile';
import { CloudResources } from './pages/CloudResources';
import { Guardrails } from './pages/Guardrails';
import { Pipelines } from './pages/Pipelines';
import { Integrations } from './pages/Integrations';
import { Settings } from './pages/Settings';
import ClusterWorkspace, { LegacyClusterRoute } from './pages/ClusterWorkspace';
import { KubernetesFleet } from './components/ClusterWorkspace/Capacity';
import { TerminalDockProvider } from './components/ClusterWorkspace/TerminalDockContext';
import GlobalTerminalDrawer from './components/ClusterWorkspace/GlobalTerminalDrawer';

const drawerWidth = 248;
const miniDrawerWidth = 68;

const obsidianBlueTheme = createTheme({
  palette: {
    mode: 'light',
    primary: {
      main: '#2563eb',
      light: '#60a5fa',
      dark: '#1d4ed8',
    },
    secondary: {
      main: '#09090b',
      light: '#27272a',
      dark: '#000000',
    },
    background: {
      default: '#f8fafc',
      paper: '#ffffff',
    },
    text: {
      primary: '#09090b',
      secondary: '#475569',
    },
  },
  shape: {
    borderRadius: 12,
  },
  typography: {
    fontFamily: '"Inter", "Roboto", "Helvetica", "Arial", sans-serif',
    h1: { fontWeight: 800 },
    h2: { fontWeight: 700 },
    h3: { fontWeight: 700 },
  },
  components: {
    MuiButton: {
      styleOverrides: {
        root: {
          textTransform: 'none',
          fontWeight: 700,
          borderRadius: 10,
        },
        containedPrimary: {
          background: 'linear-gradient(135deg, #09090b 0%, #2563eb 100%)',
          color: '#ffffff',
          boxShadow: '0 8px 18px -6px rgba(37, 99, 235, 0.42)',
          '&:hover': {
            background: 'linear-gradient(135deg, #000000 0%, #1d4ed8 100%)',
            boxShadow: '0 12px 24px -6px rgba(37, 99, 235, 0.5)',
          },
          '&.Mui-disabled': {
            background: '#e2e8f0',
            color: '#64748b',
            boxShadow: 'none',
          },
        },
      },
    },
    MuiDialog: {
      styleOverrides: {
        paper: {
          backgroundColor: '#ffffff',
          backgroundImage: 'none',
          borderRadius: 16,
          border: '1px solid rgba(15, 23, 42, 0.14)',
          boxShadow: '0 28px 64px -16px rgba(9, 9, 11, 0.45)',
        },
      },
    },
    MuiBackdrop: {
      styleOverrides: {
        root: {
          backgroundColor: 'rgba(9, 9, 11, 0.62)',
        },
      },
    },
  },
});

const ROUTE_TITLES: Record<string, string> = {
  '/login': 'Sign In | Tesserak',
  '/register': 'Create Account | Tesserak',
  '/signup': 'Create Account | Tesserak',
  '/overview': 'Overview | Tesserak',
  '/dashboard': 'Overview | Tesserak',
  '/clusters': 'Clusters (EKS) | Tesserak',
  '/clusters/workspaces/fleet': 'Kubernetes Fleet | Tesserak',
  '/create-cluster': 'Launch EKS Cluster | Tesserak',
  '/resources': 'Cloud Resources | Tesserak',
  '/infrastructure': 'Cloud Resources | Tesserak',
  '/pipelines': 'CI/CD Pipelines | Tesserak',
  '/guardrails': 'Guardrails | Tesserak',
  '/security': 'Guardrails | Tesserak',
  '/integrations': 'Integrations | Tesserak',
  '/connectors': 'Integrations | Tesserak',
  '/settings': 'Settings | Tesserak',
  '/profile': 'Profile & Identity | Tesserak',
};

const navItems = [
  { label: 'Overview', path: '/overview', icon: <DashboardIcon /> },
  { label: 'Clusters (EKS)', path: '/clusters', icon: <StorageIcon /> },
  { label: 'Resource Browser', path: '/clusters/workspaces/fleet', icon: <ResourceBrowserIcon /> },
  { label: 'Cloud Resources', path: '/resources', icon: <CloudQueueIcon /> },
  { label: 'CI/CD Pipelines', path: '/pipelines', icon: <PipelineIcon /> },
  { label: 'Guardrails', path: '/guardrails', icon: <GuardrailIcon /> },
  { label: 'Integrations', path: '/integrations', icon: <CableIcon /> },
  { label: 'Settings', path: '/settings', icon: <SettingsIcon /> },
];

interface LayoutProps {
  children: React.ReactNode;
  onLogout: () => void;
  currentUser: string;
  authProviderLabel: string;
  onToast?: (message: string, severity?: 'success' | 'error') => void;
}

const SIDEBAR_OPEN_KEY = 'tesserak_sidebar_open';

const Layout: React.FC<LayoutProps> = ({
  children,
  onLogout,
  currentUser,
  authProviderLabel,
  onToast,
}) => {
  const [mobileOpen, setMobileOpen] = useState(false);
  const [desktopOpen, setDesktopOpen] = useState<boolean>(() => {
    try {
      const saved = localStorage.getItem(SIDEBAR_OPEN_KEY);
      return saved === null ? true : saved === 'true';
    } catch {
      return true;
    }
  });
  const [anchorEl, setAnchorEl] = useState<null | HTMLElement>(null);
  const [workspaceAnchorEl, setWorkspaceAnchorEl] = useState<null | HTMLElement>(null);
  const [createOrgOpen, setCreateOrgOpen] = useState(false);
  const [newOrgName, setNewOrgName] = useState('');
  const [newOrgSlug, setNewOrgSlug] = useState('');
  const [creatingOrg, setCreatingOrg] = useState(false);
  const [createOrgError, setCreateOrgError] = useState<string | null>(null);
  const [settingDefaultOrgId, setSettingDefaultOrgId] = useState<string | null>(null);
  const navigate = useNavigate();
  const location = useLocation();

  useEffect(() => {
    const workspace = location.pathname.match(/^\/clusters\/[^/]+\/[^/]+\/[^/]+\/(overview|browse|terminal)$/);
    const workspaceTitles: Record<string, string> = { overview: 'Cluster Health', browse: 'Resource Browser', terminal: 'Cluster Terminal' };
    const title = ROUTE_TITLES[location.pathname] || (workspace ? `${workspaceTitles[workspace[1]]} | Tesserak`
      : location.pathname.startsWith('/clusters/') ? 'Cluster Details | Tesserak' : 'Tesserak | EKS & Cloud IDP');
    document.title = title;
  }, [location.pathname]);

  const { sessionUser, orgs, activeOrg, activeOrgId, switchOrg, createOrg, setDefaultOrg } =
    useTesserakAuth();
  const workspaceLabel = activeOrg?.name || sessionUser?.organization || 'Personal Workspace';

  const handleSetDefaultOrg = async (targetOrgId: string, targetOrgName: string) => {
    setSettingDefaultOrgId(targetOrgId);
    try {
      await setDefaultOrg(targetOrgId);
      onToast?.(`${targetOrgName} is now your default workspace.`, 'success');
    } catch (err) {
      onToast?.(
        err instanceof Error ? err.message : 'Failed to set default workspace',
        'error'
      );
    } finally {
      setSettingDefaultOrgId(null);
    }
  };

  const handleCreateOrgSubmit = async (e: React.FormEvent) => {
    e.preventDefault();
    if (!newOrgName.trim()) {
      setCreateOrgError('Organization name is required.');
      return;
    }
    setCreatingOrg(true);
    setCreateOrgError(null);
    try {
      await createOrg({
        name: newOrgName.trim(),
        slug: newOrgSlug.trim() || undefined,
        accountType: 'organization',
      });
      setCreateOrgOpen(false);
      setNewOrgName('');
      setNewOrgSlug('');
    } catch (err) {
      setCreateOrgError(err instanceof Error ? err.message : 'Failed to create organization');
    } finally {
      setCreatingOrg(false);
    }
  };
  const users = JSON.parse(localStorage.getItem('users') || '{}');
  const userProfile = users[currentUser] || { firstName: currentUser.split('@')[0], lastName: '' };
  const avatarSrc = sessionUser?.avatarUrl || userProfile.avatarUrl || undefined;
  const initials =
    ((sessionUser?.firstName?.[0] || userProfile.firstName?.[0] || currentUser[0] || 'T') +
      (sessionUser?.lastName?.[0] || userProfile.lastName?.[0] || '')).toUpperCase();

  const handleNav = (path: string) => {
    navigate(path);
    setMobileOpen(false);
  };

  const renderDrawerContent = (collapsed: boolean, temporaryOverlay: boolean = false) => (
    <Box
      sx={{
        height: '100%',
        display: 'flex',
        flexDirection: 'column',
        bgcolor: '#09090b',
        color: '#ffffff',
        borderRight: '1px solid rgba(59, 130, 246, 0.25)',
      }}
    >
      <Toolbar
        sx={{
          px: collapsed ? 1 : temporaryOverlay ? 2.5 : { xs: 1, md: 2.5 },
          justifyContent: collapsed ? 'center' : temporaryOverlay ? 'flex-start' : { xs: 'center', md: 'flex-start' },
          minHeight: 64,
        }}
      >
        <Box
          component="button"
          type="button"
          onClick={() => handleNav('/overview')}
          aria-label="Go to Overview"
          sx={{
            display: 'flex',
            alignItems: 'center',
            gap: 1.25,
            background: 'none',
            border: 'none',
            p: 0.5,
            borderRadius: 1.5,
            cursor: 'pointer',
            color: 'inherit',
            textAlign: 'left',
          }}
        >
          <TesserakLogo size={28} variant="light" />
          {!collapsed && (
            <Box sx={{ display: temporaryOverlay ? 'block' : { xs: 'none', md: 'block' } }}>
              <Typography variant="subtitle1" sx={{ fontWeight: 800, color: '#ffffff', lineHeight: 1.1 }}>
                Tesserak
              </Typography>
              <Typography variant="caption" sx={{ color: '#60a5fa', fontWeight: 700, fontSize: '0.68rem' }}>
                EKS &amp; CLOUD IDP
              </Typography>
            </Box>
          )}
        </Box>
      </Toolbar>
      <Divider sx={{ borderColor: 'rgba(255,255,255,0.08)' }} />
      <List
        component="nav"
        aria-label="Primary navigation"
        sx={{
          px: collapsed ? 1 : temporaryOverlay ? 1.5 : { xs: 1, md: 1.5 },
          py: 2,
          flexGrow: 1,
        }}
      >
        {navItems.map((item) => {
          const isWorkspacePath =
            location.pathname === '/clusters/workspaces/fleet' ||
            /^\/clusters\/[^/]+\/[^/]+\/[^/]+\/(overview|browse|terminal)$/.test(location.pathname);
          const isActive =
            location.pathname === item.path ||
            (item.path === '/overview' &&
              (location.pathname === '/' || location.pathname === '/dashboard')) ||
            (item.path === '/clusters/workspaces/fleet' && isWorkspacePath) ||
            (item.path === '/clusters' &&
              !isWorkspacePath &&
              (location.pathname === '/create-cluster' || location.pathname.startsWith('/clusters/'))) ||
            (item.path === '/resources' && location.pathname === '/infrastructure') ||
            (item.path === '/guardrails' && location.pathname === '/security') ||
            (item.path === '/integrations' && location.pathname === '/connectors');

          const navButton = (
            <ListItemButton
              onClick={() => handleNav(item.path)}
              aria-label={item.label}
              selected={isActive}
              sx={{
                borderRadius: 2.2,
                py: 1,
                minHeight: 44,
                px: collapsed ? 1 : temporaryOverlay ? 1.5 : { xs: 1, md: 1.5 },
                justifyContent: collapsed ? 'center' : temporaryOverlay ? 'flex-start' : { xs: 'center', md: 'flex-start' },
                bgcolor: isActive ? 'rgba(37, 99, 235, 0.22)' : 'transparent',
                border: isActive ? '1px solid rgba(96, 165, 250, 0.45)' : '1px solid transparent',
                color: isActive ? '#ffffff' : '#cbd5e1',
                cursor: 'pointer',
                '&.Mui-selected': {
                  bgcolor: 'rgba(37, 99, 235, 0.22)',
                  '&:hover': {
                    bgcolor: 'rgba(37, 99, 235, 0.28)',
                  },
                },
                '&:hover': {
                  bgcolor: isActive ? 'rgba(37, 99, 235, 0.28)' : 'rgba(255, 255, 255, 0.06)',
                  color: '#ffffff',
                },
              }}
            >
              <ListItemIcon
                sx={{
                  color: isActive ? '#60a5fa' : '#94a3b8',
                  minWidth: collapsed ? 0 : temporaryOverlay ? 38 : { xs: 0, md: 38 },
                  justifyContent: 'center',
                }}
              >
                {item.icon}
              </ListItemIcon>
              {!collapsed && (
                <ListItemText
                  primary={item.label}
                  sx={{ display: temporaryOverlay ? 'block' : { xs: 'none', md: 'block' }, m: 0 }}
                  primaryTypographyProps={{
                    fontSize: '0.88rem',
                    fontWeight: isActive ? 700 : 500,
                    noWrap: true,
                  }}
                />
              )}
            </ListItemButton>
          );

          return (
            <ListItem key={item.path} disablePadding sx={{ mb: 0.6 }}>
              <Tooltip title={item.label} placement="right" arrow enterDelay={collapsed ? 150 : 600}>
                {navButton}
              </Tooltip>
            </ListItem>
          );
        })}
      </List>
      <Box
        sx={{
          p: collapsed ? 1.25 : temporaryOverlay ? 2 : { xs: 1.25, md: 2 },
          borderTop: '1px solid rgba(255,255,255,0.08)',
          display: 'flex',
          justifyContent: 'center',
        }}
      >
        {!collapsed ? (
          <Chip
            label={authProviderLabel}
            size="small"
            sx={{
              display: temporaryOverlay ? 'inline-flex' : { xs: 'none', md: 'inline-flex' },
              width: '100%',
              bgcolor: '#18181b',
              color: '#93c5fd',
              border: '1px solid rgba(59, 130, 246, 0.35)',
              fontWeight: 700,
              fontSize: '0.72rem',
            }}
          />
        ) : (
          <Tooltip title={authProviderLabel} placement="right" arrow>
            <Box
              aria-label={authProviderLabel}
              sx={{
                width: 34,
                height: 34,
                borderRadius: 1.5,
                bgcolor: '#18181b',
                border: '1px solid rgba(59, 130, 246, 0.35)',
                display: 'flex',
                alignItems: 'center',
                justifyContent: 'center',
                color: '#93c5fd',
              }}
            >
              <GuardrailIcon sx={{ fontSize: 18 }} />
            </Box>
          </Tooltip>
        )}
      </Box>
    </Box>
  );

  return (
    <Box sx={{ display: 'flex', minHeight: '100vh', bgcolor: '#f8fafc' }}>
      <a href="#main-content" className="skip-link">
        Skip to main content
      </a>
      <AppBar
        position="fixed"
        elevation={0}
        sx={{
          zIndex: (theme) => theme.zIndex.drawer + 1,
          bgcolor: '#09090b',
          borderBottom: '1px solid rgba(37, 99, 235, 0.38)',
        }}
      >
        <Toolbar sx={{ justifyContent: 'space-between' }}>
          <Box sx={{ display: 'flex', alignItems: 'center', gap: 1.5 }}>
            <IconButton
              color="inherit"
              edge="start"
              aria-label="Toggle navigation drawer"
              onClick={() => {
                if (window.innerWidth < 900) {
                  setMobileOpen(!mobileOpen);
                } else {
                  setDesktopOpen((prev) => {
                    const next = !prev;
                    try {
                      localStorage.setItem(SIDEBAR_OPEN_KEY, String(next));
                    } catch {
                      // Ignore localStorage access errors
                    }
                    return next;
                  });
                }
              }}
            >
              <MenuIcon />
            </IconButton>
            <IconButton
              onClick={() => handleNav('/overview')}
              aria-label="Tesserak Home"
              sx={{ p: 0.25, borderRadius: 1.5 }}
            >
              <TesserakLogo size={30} variant="light" />
            </IconButton>
            <Box>
              <Typography
                variant="h6"
                component="button"
                type="button"
                onClick={() => handleNav('/overview')}
                sx={{
                  display: 'block',
                  background: 'none',
                  border: 'none',
                  p: 0,
                  fontWeight: 800,
                  color: '#ffffff',
                  lineHeight: 1.1,
                  cursor: 'pointer',
                  textAlign: 'left',
                }}
              >
                Tesserak
              </Typography>
              <Box sx={{ display: { xs: 'none', sm: 'flex' }, alignItems: 'center', gap: 0.75 }}>
                {[
                  { label: 'EKS Manager', path: '/clusters' },
                  { label: 'Resources', path: '/resources' },
                  { label: 'Guardrails', path: '/guardrails' },
                  { label: 'Pipelines', path: '/pipelines' },
                ].map((link, idx) => (
                  <React.Fragment key={link.path}>
                    {idx > 0 && (
                      <Typography variant="caption" sx={{ color: '#64748b' }}>
                        ·
                      </Typography>
                    )}
                    <Box
                      component="button"
                      type="button"
                      onClick={() => handleNav(link.path)}
                      sx={{
                        background: 'none',
                        border: 'none',
                        p: 0,
                        font: 'inherit',
                        fontSize: '0.75rem',
                        color: '#93c5fd',
                        cursor: 'pointer',
                        '&:hover': { textDecoration: 'underline', color: '#ffffff' },
                      }}
                    >
                      {link.label}
                    </Box>
                  </React.Fragment>
                ))}
              </Box>
            </Box>
          </Box>

          <Box sx={{ display: 'flex', alignItems: 'center', gap: 1.5 }}>
            <Button
              size="small"
              variant="outlined"
              data-testid="workspace-switcher"
              aria-label="Switch workspace"
              onClick={(e) => setWorkspaceAnchorEl(e.currentTarget)}
              startIcon={
                activeOrg?.isPersonal ? (
                  <PersonIcon sx={{ fontSize: 16, color: '#60a5fa' }} />
                ) : (
                  <BusinessIcon sx={{ fontSize: 16, color: '#60a5fa' }} />
                )
              }
              endIcon={<ArrowDownIcon sx={{ fontSize: 16, color: '#93c5fd' }} />}
              sx={{
                color: '#ffffff',
                borderColor: 'rgba(59, 130, 246, 0.45)',
                bgcolor: 'rgba(37, 99, 235, 0.14)',
                borderRadius: 2,
                px: 1.25,
                py: 0.45,
                maxWidth: { xs: 170, sm: 260 },
                '&:hover': {
                  borderColor: '#60a5fa',
                  bgcolor: 'rgba(37, 99, 235, 0.24)',
                },
              }}
            >
              <Box sx={{ display: 'flex', alignItems: 'center', gap: 0.75, minWidth: 0 }}>
                <Typography
                  variant="caption"
                  noWrap
                  sx={{ fontWeight: 700, color: '#ffffff', fontSize: '0.78rem' }}
                >
                  {workspaceLabel}
                </Typography>
                {activeOrg?.baseRole && (
                  <Chip
                    size="small"
                    label={activeOrg.baseRole}
                    sx={{
                      height: 18,
                      fontSize: '0.65rem',
                      fontWeight: 700,
                      textTransform: 'capitalize',
                      bgcolor: 'rgba(96, 165, 250, 0.22)',
                      color: '#bfdbfe',
                      display: { xs: 'none', md: 'inline-flex' },
                      '& .MuiChip-label': { px: 0.75 },
                    }}
                  />
                )}
              </Box>
            </Button>
            <Menu
              anchorEl={workspaceAnchorEl}
              open={Boolean(workspaceAnchorEl)}
              onClose={() => setWorkspaceAnchorEl(null)}
              PaperProps={{
                sx: {
                  minWidth: 310,
                  borderRadius: 2.5,
                  border: '1px solid rgba(15, 23, 42, 0.12)',
                },
              }}
            >
              <Box sx={{ px: 2, py: 1 }}>
                <Typography
                  variant="overline"
                  sx={{ fontWeight: 800, color: '#64748b', letterSpacing: '0.08em' }}
                >
                  Workspaces
                </Typography>
              </Box>
              {orgs.length === 0 ? (
                <MenuItem disabled>
                  <ListItemIcon>
                    <PersonIcon fontSize="small" />
                  </ListItemIcon>
                  <ListItemText primary={workspaceLabel} secondary="Default workspace" />
                </MenuItem>
              ) : (
                orgs.map((org) => {
                  const selected = org.id === (activeOrg?.id || activeOrgId);
                  return (
                    <MenuItem
                      key={org.id}
                      selected={selected}
                      onClick={() => {
                        setWorkspaceAnchorEl(null);
                        switchOrg(org.id);
                      }}
                      sx={{ py: 1, gap: 1 }}
                    >
                      <ListItemIcon sx={{ minWidth: 30 }}>
                        {org.isPersonal ? (
                          <PersonIcon fontSize="small" color={selected ? 'primary' : 'inherit'} />
                        ) : (
                          <BusinessIcon fontSize="small" color={selected ? 'primary' : 'inherit'} />
                        )}
                      </ListItemIcon>
                      <ListItemText
                        primary={org.name}
                        secondary={org.isPersonal ? 'Personal' : org.slug}
                        primaryTypographyProps={{ fontWeight: selected ? 700 : 600, fontSize: '0.88rem' }}
                        secondaryTypographyProps={{ fontSize: '0.72rem' }}
                      />
                      <Chip
                        size="small"
                        label={org.baseRole}
                        sx={{
                          height: 20,
                          fontSize: '0.68rem',
                          fontWeight: 700,
                          textTransform: 'capitalize',
                          bgcolor: selected ? '#dbeafe' : '#f1f5f9',
                          color: selected ? '#1d4ed8' : '#475569',
                        }}
                      />
                      {orgs.length > 1 && org.isDefault && (
                        <Chip
                          size="small"
                          icon={<StarIcon sx={{ fontSize: 13, color: '#b45309 !important' }} />}
                          label="Default"
                          sx={{
                            height: 20,
                            fontSize: '0.66rem',
                            fontWeight: 700,
                            bgcolor: '#fef3c7',
                            color: '#92400e',
                          }}
                        />
                      )}
                      {orgs.length > 1 && !org.isDefault && (
                        <Tooltip title="Set as default workspace">
                          <span>
                            <IconButton
                              size="small"
                              aria-label={`Set ${org.name} as default workspace`}
                              disabled={settingDefaultOrgId === org.id}
                              onMouseDown={(e) => e.stopPropagation()}
                              onClick={(e) => {
                                e.stopPropagation();
                                void handleSetDefaultOrg(org.id, org.name);
                              }}
                              sx={{
                                color: '#94a3b8',
                                p: 0.35,
                                '&:hover': {
                                  color: '#f59e0b',
                                  bgcolor: 'rgba(245, 158, 11, 0.12)',
                                },
                              }}
                            >
                              <StarBorderIcon sx={{ fontSize: 17 }} />
                            </IconButton>
                          </span>
                        </Tooltip>
                      )}
                      {selected && <CheckIcon fontSize="small" color="primary" />}
                    </MenuItem>
                  );
                })
              )}
              <Divider sx={{ my: 0.5 }} />
              <MenuItem
                onClick={() => {
                  setWorkspaceAnchorEl(null);
                  setCreateOrgError(null);
                  setCreateOrgOpen(true);
                }}
                sx={{ color: '#2563eb', fontWeight: 700 }}
              >
                <ListItemIcon>
                  <AddIcon fontSize="small" sx={{ color: '#2563eb' }} />
                </ListItemIcon>
                + Create Organization
              </MenuItem>
            </Menu>
            <Typography variant="caption" sx={{ color: '#cbd5e1', display: { xs: 'none', sm: 'block' } }}>
              {currentUser}
            </Typography>
            <IconButton
              aria-label="Open user menu"
              onClick={(e) => setAnchorEl(e.currentTarget)}
              sx={{ p: 0.4 }}
            >
              <Avatar
                src={avatarSrc}
                imgProps={{ referrerPolicy: 'no-referrer' }}
                sx={{
                  width: 36,
                  height: 36,
                  bgcolor: '#2563eb',
                  color: '#ffffff',
                  fontWeight: 700,
                  border: '2px solid rgba(255,255,255,0.28)',
                }}
              >
                {initials}
              </Avatar>
            </IconButton>
            <Menu
              anchorEl={anchorEl}
              open={Boolean(anchorEl)}
              onClose={() => setAnchorEl(null)}
            >
              <MenuItem
                onClick={() => {
                  setAnchorEl(null);
                  navigate('/profile');
                }}
              >
                <ListItemIcon>
                  <PersonIcon fontSize="small" />
                </ListItemIcon>
                Profile &amp; Identity
              </MenuItem>
              <MenuItem
                onClick={() => {
                  setAnchorEl(null);
                  navigate('/settings');
                }}
              >
                <ListItemIcon>
                  <SettingsIcon fontSize="small" />
                </ListItemIcon>
                Platform Settings
              </MenuItem>
              <Divider />
              <MenuItem
                onClick={() => {
                  setAnchorEl(null);
                  navigate('/login', { replace: true });
                  onLogout();
                }}
              >
                <ListItemIcon>
                  <LogoutIcon fontSize="small" />
                </ListItemIcon>
                Sign Out
              </MenuItem>
            </Menu>
          </Box>
        </Toolbar>
      </AppBar>

      {/* Mobile Temporary Overlay Drawer */}
      <Drawer
        variant="temporary"
        open={mobileOpen}
        onClose={() => setMobileOpen(false)}
        sx={{
          display: { xs: 'block', md: 'none' },
          '& .MuiDrawer-paper': { width: drawerWidth, boxSizing: 'border-box', bgcolor: '#09090b' },
        }}
      >
        {renderDrawerContent(false, true)}
      </Drawer>

      {/* Permanent Navigation Rail (expanded or collapsed mini-icon rail on desktop; compact icon rail on mobile) */}
      <Drawer
        variant="permanent"
        sx={{
          width: { xs: miniDrawerWidth, md: desktopOpen ? drawerWidth : miniDrawerWidth },
          flexShrink: 0,
          transition: (theme) =>
            theme.transitions.create('width', {
              easing: theme.transitions.easing.sharp,
              duration: theme.transitions.duration.shorter,
            }),
          '& .MuiDrawer-paper': {
            width: { xs: miniDrawerWidth, md: desktopOpen ? drawerWidth : miniDrawerWidth },
            boxSizing: 'border-box',
            bgcolor: '#09090b',
            borderRight: 'none',
            overflowX: 'hidden',
            transition: (theme) =>
              theme.transitions.create('width', {
                easing: theme.transitions.easing.sharp,
                duration: theme.transitions.duration.shorter,
              }),
          },
        }}
      >
        {renderDrawerContent(!desktopOpen)}
      </Drawer>

      <Box
        sx={{
          flexGrow: 1,
          minWidth: 0,
          display: 'flex',
          flexDirection: 'column',
          minHeight: '100vh',
        }}
      >
        <Box
          component="main"
          id="main-content"
          tabIndex={-1}
          sx={{
            flexGrow: 1,
            minWidth: 0,
            p: { xs: 2, sm: 3.5 },
            pb: { xs: 8, sm: 9 },
            mt: '64px',
            maxWidth: '100%',
            overflowX: 'hidden',
            outline: 'none',
          }}
        >
          {children}
        </Box>
        <GlobalTerminalDrawer
          currentPathname={location.pathname}
          onNavigate={(target) => navigate(target)}
          sidebarWidthPx={desktopOpen ? drawerWidth : miniDrawerWidth}
          miniWidthPx={miniDrawerWidth}
        />
      </Box>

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

const appendWorkspaceParam = (path: string, workspaceSlug?: string | null): string => {
  const cleanWs = (workspaceSlug || '').trim();
  if (!cleanWs) return path;
  const [basePath, rawQuery = ''] = path.split('?');
  const params = new URLSearchParams(rawQuery);
  if (!params.has('workspace')) {
    params.set('workspace', cleanWs);
  }
  const qs = params.toString();
  return qs ? `${basePath}?${qs}` : basePath;
};

const RouteRedirect: React.FC<{ to: string; preserveReturnTo?: boolean }> = ({
  to,
  preserveReturnTo = false,
}) => {
  const navigate = useNavigate();
  const location = useLocation();

  useEffect(() => {
    const currentSearch =
      location.search || (typeof window !== 'undefined' ? window.location.search : '') || '';
    const currentWs = (new URLSearchParams(currentSearch).get('workspace') || '').trim();

    if (
      preserveReturnTo &&
      location.pathname &&
      location.pathname !== '/' &&
      location.pathname !== '/login' &&
      location.pathname !== '/register' &&
      location.pathname !== '/signup'
    ) {
      try {
        sessionStorage.setItem(
          POST_LOGIN_REDIRECT_KEY,
          `${location.pathname}${currentSearch}`
        );
      } catch {
        // Ignore sessionStorage access errors
      }
    }
    navigate(appendWorkspaceParam(to, currentWs), { replace: true });
  }, [location.pathname, location.search, navigate, preserveReturnTo, to]);

  return null;
};

const PostLoginRedirect: React.FC = () => {
  const navigate = useNavigate();
  const location = useLocation();
  const { activeOrg } = useTesserakAuth();

  useEffect(() => {
    const target = consumePostLoginRedirect();
    const currentSearch =
      location.search || (typeof window !== 'undefined' ? window.location.search : '') || '';
    const urlWs = (new URLSearchParams(currentSearch).get('workspace') || '').trim();
    navigate(appendWorkspaceParam(target, urlWs || activeOrg?.slug), { replace: true });
  }, [activeOrg?.slug, location.search, navigate]);

  return null;
};

const AppShell: React.FC = () => {
  const location = useLocation();
  const navigate = useNavigate();
  const {
    isAuthenticated,
    isLoading,
    userEmail,
    sessionKey,
    sessionUser,
    orgs,
    activeOrg,
    switchOrg,
    logout,
    registerRouterBridge,
  } = useTesserakAuth();
  const [appToast, setAppToast] = useState<{
    message: string;
    severity: 'success' | 'error';
  } | null>(null);

  const locationRef = useRef(location);
  locationRef.current = location;
  const navigateRef = useRef(navigate);
  navigateRef.current = navigate;
  const prevLocationSearchRef = useRef<string>(location.search);

  useLayoutEffect(() => {
    registerRouterBridge?.({
      getLocation: () => ({
        pathname: locationRef.current.pathname,
        search: locationRef.current.search,
      }),
      navigate: (to, options) => navigateRef.current(to, options),
    });
    return () => registerRouterBridge?.(null);
  }, [registerRouterBridge]);

  useEffect(() => {
    if (!isAuthenticated || !userEmail) {
      prevLocationSearchRef.current = location.search;
      return;
    }

    const prevSearch = prevLocationSearchRef.current;
    prevLocationSearchRef.current = location.search;

    const currentParams = new URLSearchParams(location.search);
    const urlWs = (currentParams.get('workspace') || '').trim();

    if (location.search !== prevSearch && urlWs && orgs.length > 0) {
      const matched = orgs.find(
        (o) =>
          o.slug.toLowerCase() === urlWs.toLowerCase() ||
          o.id.toLowerCase() === urlWs.toLowerCase()
      );
      if (matched && matched.id !== activeOrg?.id) {
        switchOrg(matched.id);
        return;
      }
    }

    if (
      location.pathname === '/' ||
      location.pathname === '/dashboard' ||
      location.pathname === '/login' ||
      location.pathname === '/register' ||
      location.pathname === '/signup'
    ) {
      return;
    }

    if (activeOrg?.slug && currentParams.get('workspace') !== activeOrg.slug) {
      currentParams.set('workspace', activeOrg.slug);
      const qs = currentParams.toString();
      navigate(`${location.pathname}${qs ? `?${qs}` : ''}`, { replace: true });
    }
  }, [
    isAuthenticated,
    userEmail,
    orgs,
    activeOrg?.id,
    activeOrg?.slug,
    location.pathname,
    location.search,
    switchOrg,
    navigate,
  ]);

  if (isLoading) {
    return (
      <ThemeProvider theme={obsidianBlueTheme}>
        <CssBaseline />
        <Box
          sx={{
            minHeight: '100vh',
            display: 'flex',
            alignItems: 'center',
            justifyContent: 'center',
            bgcolor: '#09090b',
            color: '#ffffff',
            gap: 2,
          }}
        >
          <TesserakLogo size={42} variant="light" />
          <Typography variant="h6" sx={{ fontWeight: 700 }}>
            Verifying Auth0 Session...
          </Typography>
        </Box>
      </ThemeProvider>
    );
  }

  if (!isAuthenticated || !userEmail) {
    return (
      <ThemeProvider theme={obsidianBlueTheme}>
        <CssBaseline />
        <Routes>
          <Route
            path="/login"
            element={
              <AuthPage
                onSuccessToast={(message) =>
                  setAppToast({ message, severity: 'success' })
                }
              />
            }
          />
          <Route
            path="/register"
            element={
              <AuthPage
                onSuccessToast={(message) =>
                  setAppToast({ message, severity: 'success' })
                }
              />
            }
          />
          <Route path="/signup" element={<RouteRedirect to="/register" />} />
          <Route path="*" element={<RouteRedirect to="/login" preserveReturnTo />} />
        </Routes>
      </ThemeProvider>
    );
  }

  const providerBadge =
    sessionUser?.authProvider === 'auth0'
      ? 'Auth0 SSO Verified'
      : sessionUser?.authProvider === 'auth0-demo-sso'
      ? 'Auth0 SSO (Dev Mode)'
      : sessionUser?.authProvider === 'email'
      ? sessionUser.accountType === 'organization'
        ? `Org Account · ${sessionUser.organization || 'Team'}`
        : 'Individual Email Account'
      : 'Local Workspace Session';

  const workspaceKey = sessionKey || userEmail;

  return (
    <ThemeProvider theme={obsidianBlueTheme}>
      <CssBaseline />
      <TerminalDockProvider key={workspaceKey} userEmail={userEmail} currentPathname={location.pathname}>
        <Layout
          onLogout={logout}
          currentUser={userEmail}
          authProviderLabel={providerBadge}
          onToast={(message, severity = 'success') =>
            setAppToast({ message, severity })
          }
        >
          <Routes key={workspaceKey}>
            <Route path="/overview" element={<Dashboard />} />
            <Route path="/dashboard" element={<RouteRedirect to="/overview" />} />
            <Route path="/" element={<PostLoginRedirect />} />
            <Route path="/login" element={<PostLoginRedirect />} />
            <Route path="/register" element={<PostLoginRedirect />} />
            <Route path="/signup" element={<PostLoginRedirect />} />
            <Route path="/clusters" element={<Clusters />} />
            <Route path="/clusters/workspaces/fleet" element={<KubernetesFleet key={workspaceKey} />} />
            <Route path="/clusters/:accountId/:region/:clusterName/overview" element={<ClusterWorkspace page="overview" />} />
            <Route path="/clusters/:accountId/:region/:clusterName/browse" element={<ClusterWorkspace page="browse" />} />
            <Route path="/clusters/:accountId/:region/:clusterName/terminal" element={<ClusterWorkspace page="terminal" />} />
            <Route path="/clusters/:clusterName" element={<LegacyClusterRoute key={workspaceKey} />} />
            <Route path="/create-cluster" element={<CreateCluster />} />
            <Route path="/resources" element={<CloudResources />} />
            <Route path="/infrastructure" element={<CloudResources />} />
            <Route path="/pipelines" element={<Pipelines />} />
            <Route path="/guardrails" element={<Guardrails />} />
            <Route path="/security" element={<Guardrails />} />
            <Route path="/integrations" element={<Integrations />} />
            <Route path="/connectors" element={<Integrations />} />
            <Route path="/settings" element={<Settings />} />
            <Route path="/profile" element={<Profile email={userEmail} />} />
            <Route path="*" element={<RouteRedirect to="/overview" />} />
          </Routes>
        </Layout>
      </TerminalDockProvider>
      <Snackbar
        open={Boolean(appToast)}
        autoHideDuration={6500}
        onClose={() => setAppToast(null)}
        anchorOrigin={{ vertical: 'top', horizontal: 'center' }}
      >
        <Alert
          severity={appToast?.severity || 'success'}
          variant="filled"
          onClose={() => setAppToast(null)}
          sx={{ width: '100%', fontWeight: 600 }}
        >
          {appToast?.message}
        </Alert>
      </Snackbar>
    </ThemeProvider>
  );
};

function App() {
  return (
    <Router>
      <TesserakAuthProvider>
        <AppShell />
      </TesserakAuthProvider>
    </Router>
  );
}

export default App;
