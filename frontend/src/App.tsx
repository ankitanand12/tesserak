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

// Cobalt system — sources of truth live in frontend/src/styles/tokens.css (oklch).
// These are the MUI-consumable hex equivalents of the same tokens.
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
  accentInk: '#f8fbfe',
  accentDeep: '#0040bb',
  accentEdge: '#003d98',
  keyFace: '#fcfdff',
  keyEdge: '#b7bec8',
  error: '#be2323',
  success: '#21763c',
  warning: '#c47d04',
  display: '"Familjen Grotesk", system-ui, sans-serif',
  body: '"IBM Plex Sans", system-ui, sans-serif',
  mono: '"JetBrains Mono", ui-monospace, monospace',
};

const keyShadow = `0 3px 0 0 ${cobalt.keyEdge}, 0 6px 8px -4px rgba(17, 24, 37, 0.28), inset 0 1px 0 rgba(255, 255, 255, 0.9)`;
const keyShadowAccent = `0 3px 0 0 ${cobalt.accentEdge}, 0 6px 8px -4px rgba(0, 64, 187, 0.45), inset 0 1px 0 rgba(255, 255, 255, 0.22)`;
const keyPress = 'inset 0 1px 2px rgba(17, 24, 37, 0.14)';

const cobaltTheme = createTheme({
  palette: {
    mode: 'light',
    primary: {
      main: cobalt.accent,
      light: cobalt.accent2,
      dark: cobalt.accentDeep,
      contrastText: cobalt.accentInk,
    },
    secondary: {
      main: cobalt.graphite2,
      contrastText: cobalt.graphiteInk,
    },
    error: { main: cobalt.error },
    warning: { main: cobalt.warning },
    success: { main: cobalt.success },
    background: {
      default: cobalt.paper,
      paper: '#ffffff',
    },
    text: {
      primary: cobalt.ink,
      secondary: cobalt.muted,
    },
    divider: cobalt.rule,
  },
  shape: {
    borderRadius: 8,
  },
  typography: {
    fontFamily: cobalt.body,
    h1: { fontFamily: cobalt.display, fontWeight: 600, letterSpacing: '-0.028em' },
    h2: { fontFamily: cobalt.display, fontWeight: 600, letterSpacing: '-0.028em' },
    h3: { fontFamily: cobalt.display, fontWeight: 600, letterSpacing: '-0.028em' },
    h4: { fontFamily: cobalt.display, fontWeight: 600, letterSpacing: '-0.028em' },
    h5: { fontFamily: cobalt.display, fontWeight: 600, letterSpacing: '-0.02em' },
    h6: { fontFamily: cobalt.display, fontWeight: 500, letterSpacing: '-0.01em' },
    subtitle1: { fontFamily: cobalt.display, fontWeight: 500, letterSpacing: '-0.01em' },
    subtitle2: { fontFamily: cobalt.display, fontWeight: 500 },
    body2: { fontSize: '0.875rem' },
    caption: { fontSize: '0.78rem', lineHeight: 1.5 },
    button: { fontFamily: cobalt.display, fontWeight: 500, textTransform: 'none', letterSpacing: 0 },
    overline: { fontFamily: cobalt.display, fontWeight: 500, textTransform: 'none', letterSpacing: 0 },
  },
  components: {
    MuiButton: {
      styleOverrides: {
        root: {
          textTransform: 'none',
          fontWeight: 500,
          fontFamily: cobalt.display,
          borderRadius: 6,
          boxShadow: 'none',
          transition:
            'transform 120ms cubic-bezier(0.16, 1, 0.3, 1), box-shadow 120ms cubic-bezier(0.16, 1, 0.3, 1), background-color 120ms ease, border-color 120ms ease, color 120ms ease',
        },
        // Keycap: a key face on a real bottom edge; the contained variant is the
        // secondary key, containedPrimary the one cobalt key per screen.
        contained: {
          background: cobalt.keyFace,
          color: cobalt.ink,
          border: `1px solid ${cobalt.rule2}`,
          boxShadow: keyShadow,
          '&:hover': {
            background: cobalt.keyFace,
            transform: 'translateY(-1px)',
          },
          '&:active': {
            transform: 'translateY(2px)',
            boxShadow: keyPress,
          },
          '&.Mui-disabled': {
            background: cobalt.paper3,
            color: cobalt.muted,
            border: 'none',
            boxShadow: 'none',
          },
        },
        containedPrimary: {
          background: cobalt.accent,
          borderColor: cobalt.accentEdge,
          color: cobalt.accentInk,
          boxShadow: keyShadowAccent,
          '&:hover': {
            background: cobalt.accent,
            transform: 'translateY(-1px)',
          },
          '&:active': {
            transform: 'translateY(2px)',
            boxShadow: 'inset 0 1px 2px rgba(9, 30, 66, 0.35)',
          },
          '&.Mui-disabled': {
            background: cobalt.paper3,
            color: cobalt.muted,
            boxShadow: 'none',
          },
        },
        containedError: {
          background: cobalt.error,
          borderColor: '#8f1a1a',
          color: '#ffffff',
          boxShadow: `0 3px 0 0 #8f1a1a, 0 6px 8px -4px rgba(143, 26, 26, 0.4)`,
          '&:hover': { background: cobalt.error },
        },
        outlined: {
          borderColor: cobalt.rule2,
          color: cobalt.ink,
          '&:hover': {
            borderColor: cobalt.accent,
            color: cobalt.accentDeep,
            backgroundColor: 'transparent',
          },
        },
        text: {
          color: cobalt.ink2,
          '&:hover': {
            backgroundColor: cobalt.paper2,
          },
        },
      },
    },
    MuiPaper: {
      styleOverrides: {
        root: {
          backgroundImage: 'none',
          boxShadow: '0 1px 2px rgba(17, 24, 37, 0.06)',
        },
      },
    },
    MuiCard: {
      styleOverrides: {
        root: {
          border: `1px solid ${cobalt.rule}`,
        },
      },
    },
    MuiDialog: {
      styleOverrides: {
        paper: {
          border: `1px solid ${cobalt.rule}`,
        },
      },
    },
    MuiTableCell: {
      styleOverrides: {
        root: {
          borderBottom: `1px solid ${cobalt.rule}`,
        },
        head: {
          fontFamily: cobalt.display,
          fontWeight: 500,
          color: cobalt.muted,
          fontSize: '0.78rem',
          backgroundColor: cobalt.paper,
        },
      },
    },
    MuiChip: {
      styleOverrides: {
        root: {
          borderRadius: 6,
          border: `1px solid ${cobalt.rule}`,
          fontSize: '0.78rem',
          fontWeight: 500,
        },
      },
    },
    MuiOutlinedInput: {
      styleOverrides: {
        root: {
          borderRadius: 6,
          '&:hover .MuiOutlinedInput-notchedOutline': {
            borderColor: cobalt.muted,
          },
          '&.Mui-focused .MuiOutlinedInput-notchedOutline': {
            borderColor: cobalt.accent,
            borderWidth: 1,
          },
        },
        notchedOutline: {
          borderColor: cobalt.rule2,
        },
      },
    },
    MuiInputLabel: {
      styleOverrides: {
        root: {
          color: cobalt.muted,
        },
      },
    },
    MuiTooltip: {
      styleOverrides: {
        tooltip: {
          backgroundColor: cobalt.graphite,
          color: cobalt.graphiteInk,
          fontFamily: cobalt.body,
          fontSize: '0.78rem',
          borderRadius: 6,
          boxShadow: 'none',
        },
        arrow: {
          color: cobalt.graphite,
        },
      },
    },
    MuiMenu: {
      styleOverrides: {
        paper: {
          border: `1px solid ${cobalt.rule}`,
          borderRadius: 8,
        },
      },
    },
    MuiMenuItem: {
      styleOverrides: {
        root: {
          '&.Mui-selected': {
            backgroundColor: cobalt.accentWash,
            color: cobalt.accentDeep,
            '&:hover': {
              backgroundColor: cobalt.accentWash,
            },
          },
        },
      },
    },
    // Segmented options sit on a sunken paper-3 tray; the chosen one is pressed.
    MuiToggleButtonGroup: {
      styleOverrides: {
        root: {
          backgroundColor: cobalt.paper3,
          borderRadius: 6,
          padding: 4,
          gap: 4,
        },
      },
    },
    MuiToggleButton: {
      styleOverrides: {
        root: {
          fontFamily: cobalt.display,
          fontWeight: 500,
          textTransform: 'none',
          color: cobalt.muted,
          border: 'none',
          borderRadius: 4,
          '&.Mui-selected': {
            backgroundColor: cobalt.keyFace,
            color: cobalt.ink,
            border: `1px solid ${cobalt.rule2}`,
            boxShadow: '0 1px 2px rgba(17, 24, 37, 0.12)',
            '&:hover': {
              backgroundColor: cobalt.keyFace,
            },
          },
        },
      },
    },
    MuiTab: {
      styleOverrides: {
        root: {
          textTransform: 'none',
          fontFamily: cobalt.display,
          fontWeight: 500,
          '&.Mui-selected': {
            color: cobalt.accentDeep,
          },
        },
      },
    },
    MuiLink: {
      styleOverrides: {
        root: {
          color: cobalt.accent,
          '&:hover': { color: cobalt.accentDeep },
        },
      },
    },
    MuiSkeleton: {
      styleOverrides: {
        root: {
          backgroundColor: cobalt.paper3,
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
        bgcolor: 'background.paper',
        color: 'text.primary',
        borderRight: `var(--rule-hair, 1px) solid ${cobalt.rule}`,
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
          {!collapsed && (
            <Box sx={{ display: temporaryOverlay ? 'block' : { xs: 'none', md: 'block' } }}>
              <Typography
                variant="subtitle1"
                sx={{ fontWeight: 600, color: cobalt.ink, lineHeight: 1.1, letterSpacing: '-0.02em' }}
              >
                Tesse<Box component="span" sx={{ color: cobalt.accent }}>rak</Box>
              </Typography>
              <Typography variant="caption" sx={{ color: cobalt.muted, fontWeight: 500, fontSize: '0.72rem' }}>
                EKS &amp; CLOUD IDP
              </Typography>
            </Box>
          )}
          {collapsed && (
            <Box
              sx={{
                width: 30,
                height: 30,
                borderRadius: '6px',
                bgcolor: cobalt.accent,
                color: cobalt.accentInk,
                display: 'flex',
                alignItems: 'center',
                justifyContent: 'center',
                fontFamily: cobalt.display,
                fontWeight: 600,
                fontSize: '0.95rem',
              }}
            >
              T
            </Box>
          )}
        </Box>
      </Toolbar>
      <Divider sx={{ borderColor: cobalt.rule }} />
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
                borderRadius: '6px',
                py: 1,
                minHeight: 44,
                px: collapsed ? 1 : temporaryOverlay ? 1.5 : { xs: 1, md: 1.5 },
                justifyContent: collapsed ? 'center' : temporaryOverlay ? 'flex-start' : { xs: 'center', md: 'flex-start' },
                bgcolor: isActive ? cobalt.accentWash : 'transparent',
                border: isActive ? `1px solid color-mix(in srgb, ${cobalt.accent} 25%, transparent)` : '1px solid transparent',
                color: isActive ? cobalt.accentDeep : cobalt.ink2,
                cursor: 'pointer',
                '&.Mui-selected': {
                  bgcolor: cobalt.accentWash,
                  '&:hover': {
                    bgcolor: cobalt.accentWash,
                  },
                },
                '&:hover': {
                  bgcolor: isActive ? cobalt.accentWash : cobalt.paper2,
                  color: isActive ? cobalt.accentDeep : cobalt.ink,
                },
              }}
            >
              <ListItemIcon
                sx={{
                  color: isActive ? cobalt.accent : cobalt.muted,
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
                    fontSize: '0.875rem',
                    fontWeight: isActive ? 500 : 400,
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
          borderTop: `1px solid ${cobalt.rule}`,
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
              bgcolor: cobalt.paper2,
              color: cobalt.ink2,
              border: `1px solid ${cobalt.rule}`,
              fontWeight: 500,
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
                borderRadius: '6px',
                bgcolor: cobalt.paper2,
                border: `1px solid ${cobalt.rule}`,
                display: 'flex',
                alignItems: 'center',
                justifyContent: 'center',
                color: cobalt.muted,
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
    <Box sx={{ display: 'flex', minHeight: '100vh', bgcolor: 'background.default' }}>
      <a href="#main-content" className="skip-link">
        Skip to main content
      </a>
      <AppBar
        position="fixed"
        elevation={0}
        sx={{
          zIndex: (theme) => theme.zIndex.drawer + 1,
          bgcolor: 'background.paper',
          borderBottom: `1px solid ${cobalt.rule}`,
          color: cobalt.ink,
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
            <Box
              component="button"
              type="button"
              onClick={() => handleNav('/overview')}
              aria-label="Tesserak Home"
              sx={{
                background: 'none',
                border: 'none',
                p: 0.25,
                cursor: 'pointer',
                display: 'flex',
                alignItems: 'baseline',
                fontFamily: cobalt.display,
                fontWeight: 600,
                fontSize: '1.05rem',
                letterSpacing: '-0.02em',
                color: cobalt.ink,
              }}
            >
              Tesse<Box component="span" sx={{ color: cobalt.accent }}>rak</Box>
            </Box>
            <Typography
              variant="caption"
              sx={{ color: cobalt.muted, display: { xs: 'none', lg: 'block' }, fontSize: '0.8rem' }}
            >
              {ROUTE_TITLES[location.pathname]?.split(' | ')[0] ||
                (location.pathname.startsWith('/clusters/') ? 'Cluster Details' : 'Tesserak')}
            </Typography>
            <Box sx={{ display: { xs: 'none', md: 'flex' }, alignItems: 'center', gap: 1.25 }}>
              {[
                { label: 'EKS Manager', path: '/clusters' },
                { label: 'Resources', path: '/resources' },
                { label: 'Guardrails', path: '/guardrails' },
                { label: 'Pipelines', path: '/pipelines' },
              ].map((link) => (
                <Box
                  key={link.path}
                  component="button"
                  type="button"
                  onClick={() => handleNav(link.path)}
                  sx={{
                    background: 'none',
                    border: 'none',
                    p: 0,
                    font: 'inherit',
                    fontSize: '0.78rem',
                    color: cobalt.muted,
                    cursor: 'pointer',
                    '&:hover': { color: cobalt.accent, textDecoration: 'underline', textUnderlineOffset: '0.16em' },
                  }}
                >
                  {link.label}
                </Box>
              ))}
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
                  <PersonIcon sx={{ fontSize: 16, color: cobalt.muted }} />
                ) : (
                  <BusinessIcon sx={{ fontSize: 16, color: cobalt.muted }} />
                )
              }
              endIcon={<ArrowDownIcon sx={{ fontSize: 16, color: cobalt.muted }} />}
              sx={{
                color: cobalt.ink,
                borderColor: cobalt.rule2,
                bgcolor: cobalt.keyFace,
                borderRadius: '6px',
                px: 1.25,
                py: 0.45,
                maxWidth: { xs: 170, sm: 260 },
                boxShadow: `0 2px 0 0 ${cobalt.keyEdge}`,
                '&:hover': {
                  borderColor: cobalt.accent,
                  bgcolor: cobalt.keyFace,
                  color: cobalt.accentDeep,
                },
              }}
            >
              <Box sx={{ display: 'flex', alignItems: 'center', gap: 0.75, minWidth: 0 }}>
                <Typography
                  variant="caption"
                  noWrap
                  sx={{ fontWeight: 500, color: cobalt.ink, fontSize: '0.8rem' }}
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
                      fontWeight: 500,
                      textTransform: 'capitalize',
                      bgcolor: cobalt.accentWash,
                      color: cobalt.accentDeep,
                      border: 'none',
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
                  borderRadius: '8px',
                  border: `1px solid ${cobalt.rule}`,
                },
              }}
            >
              <Box sx={{ px: 2, py: 1 }}>
                <Typography
                  variant="overline"
                  sx={{ fontWeight: 500, color: cobalt.muted, letterSpacing: 0 }}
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
                        primaryTypographyProps={{ fontWeight: selected ? 500 : 400, fontSize: '0.875rem' }}
                        secondaryTypographyProps={{ fontSize: '0.72rem' }}
                      />
                      <Chip
                        size="small"
                        label={org.baseRole}
                        sx={{
                          height: 20,
                          fontSize: '0.68rem',
                          fontWeight: 500,
                          textTransform: 'capitalize',
                          bgcolor: selected ? cobalt.accentWash : cobalt.paper2,
                          color: selected ? cobalt.accentDeep : cobalt.ink2,
                          border: 'none',
                        }}
                      />
                      {orgs.length > 1 && org.isDefault && (
                        <Chip
                          size="small"
                          icon={<StarIcon sx={{ fontSize: 13, color: `${cobalt.warning} !important` }} />}
                          label="Default"
                          sx={{
                            height: 20,
                            fontSize: '0.66rem',
                            fontWeight: 500,
                            bgcolor: 'rgba(196, 125, 4, 0.12)',
                            color: '#8a5a03',
                            border: 'none',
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
                                color: cobalt.muted,
                                p: 0.35,
                                '&:hover': {
                                  color: cobalt.warning,
                                  bgcolor: 'rgba(196, 125, 4, 0.1)',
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
                sx={{ color: cobalt.accentDeep, fontWeight: 500 }}
              >
                <ListItemIcon>
                  <AddIcon fontSize="small" sx={{ color: cobalt.accent }} />
                </ListItemIcon>
                + Create Organization
              </MenuItem>
            </Menu>
            <Typography variant="caption" sx={{ color: cobalt.muted, display: { xs: 'none', sm: 'block' } }}>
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
                  width: 34,
                  height: 34,
                  bgcolor: cobalt.graphite,
                  color: cobalt.graphiteInk,
                  fontFamily: cobalt.display,
                  fontWeight: 600,
                  fontSize: '0.8rem',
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
          '& .MuiDrawer-paper': { width: drawerWidth, boxSizing: 'border-box', bgcolor: 'background.paper' },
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
            bgcolor: 'background.paper',
            borderRight: `1px solid ${cobalt.rule}`,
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
          <DialogActions sx={{ px: 3, pb: 2.5, bgcolor: cobalt.paper2 }}>
            <Button
              onClick={() => setCreateOrgOpen(false)}
              disabled={creatingOrg}
              sx={{ color: cobalt.ink2 }}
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
      <ThemeProvider theme={cobaltTheme}>
        <CssBaseline />
        <Box
          sx={{
            minHeight: '100vh',
            display: 'flex',
            alignItems: 'center',
            justifyContent: 'center',
            bgcolor: 'background.default',
            color: 'text.primary',
            gap: 2,
          }}
        >
          <Typography
            variant="h6"
            sx={{ fontFamily: cobalt.display, fontWeight: 600, letterSpacing: '-0.02em' }}
          >
            Tesse<Box component="span" sx={{ color: cobalt.accent }}>rak</Box>
          </Typography>
          <Typography variant="body2" sx={{ color: cobalt.muted }}>
            Verifying Auth0 Session...
          </Typography>
        </Box>
      </ThemeProvider>
    );
  }

  if (!isAuthenticated || !userEmail) {
    return (
      <ThemeProvider theme={cobaltTheme}>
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
    <ThemeProvider theme={cobaltTheme}>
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
