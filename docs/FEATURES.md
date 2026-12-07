# Feature Catalog

Living inventory of implemented features and capabilities in **Tesserak** (`/Users/ankit/TW/tesserak`).

## Feature Index

| Feature | Status | Key Entrypoints / Files | Last Updated |
| :--- | :--- | :--- | :--- |
| Platform Overview Dashboard | Active | `frontend/src/pages/Dashboard.tsx` (`/overview`), `backend/tesserak_router.py` (`GET /api/overview`) | 2026-12-04 |
| Authentication, SSO & Profile Management | Active | `backend/auth.py`, `backend/cluster_access.py`, `backend/db.py` (`UserRecord`, `EmailVerificationRecord`), `backend/tesserak_router.py`, `frontend/src/auth/AuthContext.tsx`, `frontend/src/components/Auth/AuthPage.tsx`, `frontend/src/pages/Profile.tsx`, `frontend/src/pages/Settings.tsx` | 2026-12-07 |
| Multi-Account AWS Connectors & Catalog Fallback | Active | `backend/connections.py`, `backend/aws_oidc.py`, `backend/templates/tesserak-aws-role.yml`, `backend/main.py`, `frontend/nginx.conf`, `frontend/src/components/Connectors/ConnectorForm.tsx`, `backend/cluster_access.py`, `backend/pipelines_service.py`, `backend/resources_service.py`, `backend/integrations_service.py`, `backend/tesserak_router.py`, `backend/cluster_explorer.py` | 2026-12-06 |
| Amazon EKS Launch Wizard & Hybrid Catalog Cache | Active | `frontend/src/pages/CreateCluster.tsx`, `frontend/src/components/CreateCluster/*`, `backend/main.py`, `backend/db.py` (`AwsCatalogCacheRecord`) | 2026-11-27 |
| EKS Cluster Inventory, Reconciliation & Deep Inspector | Active | `frontend/src/pages/Clusters.tsx`, `frontend/src/pages/ClusterDetails.tsx`, `frontend/src/components/Clusters/{NodeDetailsDialog,NodeGroupDetailsDialog,PodDetailsDialog,AddOnDetailsDialog}.tsx`, `backend/main.py` | 2026-11-28 |
| Kubernetes Fleet, Resource Browser & Cluster Terminal | Active (Connector & Enterprise modes) | `frontend/src/pages/ClusterWorkspace.tsx`, `frontend/src/components/ClusterWorkspace/*`, `backend/cache_backend.py`, `backend/cluster_access.py`, `backend/cluster_explorer.py`, `backend/toolbox.py`, `backend/toolbox_connector.py`, `backend/toolbox/pod_manifest.yaml`, `backend/k8s_ws.py` | 2026-12-06 |
| Live AWS Cloud Resources & Drift Remediation | Active | `frontend/src/pages/CloudResources.tsx`, `backend/resources_service.py`, `backend/tesserak_router.py` | 2026-12-06 |
| GitOps CI/CD Pipelines Runner | Active | `frontend/src/pages/Pipelines.tsx`, `backend/pipelines_service.py`, `backend/tesserak_router.py` | 2026-12-06 |
| Policy Guardrails & Approval Workflows | Active | `frontend/src/pages/Guardrails.tsx`, `backend/resources_service.py`, `backend/tesserak_router.py` | 2026-12-06 |
| Third-Party Integrations Hub | Active | `frontend/src/pages/Integrations.tsx`, `backend/integrations_service.py`, `backend/tesserak_router.py` | 2026-12-06 |
| PostgreSQL Persistence & Encrypted Secrets | Active | `backend/db.py` (`enc:v2:` per-org DEK, `migrate_legacy_user_tenants`), `backend/migrate_json_to_pg.py` | 2026-12-07 |
| Multi-Tenant Organizations & Workspace Portability | Active | `backend/db.py`, `backend/org_context.py`, `backend/org_portability.py`, `backend/test_multitenant_orgs.py`, `frontend/src/auth/AuthContext.tsx`, `frontend/src/utils/swrCache.ts`, `frontend/src/App.tsx`, `frontend/src/pages/Settings.tsx` | 2026-12-07 |
| Team Invites, RBAC Policies & Dynamic Terminal Pod RBAC | Active | `backend/db.py`, `backend/rbac_policy.py`, `backend/org_context.py`, `backend/org_portability.py`, `backend/cluster_access.py`, `backend/cluster_explorer.py`, `backend/toolbox_connector.py`, `backend/tesserak_router.py`, `backend/main.py`, `backend/test_rbac_policies.py`, `frontend/src/types/user.ts`, `frontend/src/auth/AuthContext.tsx`, `frontend/src/pages/Settings.tsx`, `frontend/src/pages/Settings.test.tsx` | 2026-12-07 |
| Clean URL Routing & Global Safety Confirmations | Active | `frontend/src/App.tsx`, `frontend/src/auth/AuthContext.tsx`, `frontend/src/config/api.ts`, `frontend/src/components/ConfirmDeleteDialog.tsx`, `backend/main.py` (`get_cors_settings`) | 2026-12-06 |
| Docker & Public HTTPS Containerized Deployment | Active | `docker-compose.yml`, `docker-compose.prod.yml`, `Caddyfile`, `.env.docker.example`, `.dockerignore`, `backend/Dockerfile`, `frontend/Dockerfile`, `frontend/nginx.conf`, `frontend/docker-entrypoint.sh`, `frontend/public/runtime-config.js`, `frontend/src/config/api.ts` | 2026-12-07 |

---

## Kubernetes Fleet, Resource Browser & Cluster Terminal

- **Status**: Active (AWS IAM Connector mode out-of-the-box; Enterprise Enrolled mode when `TESSERAK_CLUSTER_ACCESS_FILE` / `TESSERAK_TOOLBOX_ENROLLMENT_FILE` are configured)
- **Purpose:** Inspect live cluster capacity via consolidated fleet telemetry, CPU/memory requests/limits, node scheduling, Kubernetes API resources (built-ins + CRDs), events, live SSE pod logs, ephemeral debug containers, and isolated in-cluster terminal pods (`kubectl`, `helm`, `k9s`, custom public Docker images) with 5-minute inactivity expiration and cleanup.
- **Entrypoints:** `/clusters/workspaces/fleet` and `/clusters/:accountId/:region/:clusterName/{overview,browse,terminal}`; also linked directly from the sidebar (`Resource Browser`), `/clusters` (`Browse`, `Terminal`), and `/clusters/:clusterName` (`Cluster health`, `Resource browser`, `Terminal`).
- **Backend Modules, Caching & Manifest Template:**
  - `backend/cache_backend.py`: Unified `CacheBackend` (`InMemoryCacheBackend` bounded LRU with `_MISSING` sentinel and `singleflight`, plus optional `RedisCacheBackend` enabled by `REDIS_URL` using `SCAN` + `UNLINK` prefix deletion and atomic `GETDEL`/Lua `pop_once` with memory fallback).
  - `backend/connections.py` & `backend/main.py`: In-memory `_ACCOUNT_CONN_CACHE` (`30s` TTL) invalidated across `ConnectionManager` instances on credential mutations, and thread-local `get_boto_client` / `_pooled_boto_client` pools with `_POOL_EPOCH` rotation (`_bump_pool_epoch` and `_LAST_BOTO3_CLIENT` detection under `_POOL_LOCK`) on credential invalidation or `boto3.client` monkeypatching.
  - `backend/cluster_access.py`: Dual-mode EKS access resolver (`ConnectorClusterAccess` via STS presigned bearer tokens, pooled keep-alive `httpx.AsyncClient`, `stream_log` for streaming logs with pre-stream error propagation, and memory/`MetadataCacheRecord` fleet discovery cache, plus strict `ClusterAccess` when `TESSERAK_CLUSTER_ACCESS_FILE` is set).
  - `backend/cluster_explorer.py`:
    - **Fleet Overview & Background Warmer**: `GET /api/kubernetes/fleet-summary` (`fleet_summary`) consolidates cluster inventory + per-cluster `/summary` checks (`asyncio.Semaphore(6)`), isolating per-cluster `summaryError` failures; `ClusterOverviewRefresher` (`startup_overview_refresher` / `shutdown_overview_refresher`) refreshes active connector users' summaries every `60s` unless enrolled mode is active or `TESSERAK_DISABLE_BG_REFRESH=1`.
    - **Resource Explorer & Caching**: Caller/IAM-scoped caching (`_caller_scope`) for API resource discovery (`GET /kinds`, `ce:gvr:` 300s singleflight), paginated inventory (`limit` up to `500` in connector mode, `10s` `ce:list:` cache, server-side `q` filter `_filter_rows_by_q`), Secret value masking, Event filters, Node details (`GET /nodes/{node_name}/detail`, `ce:node:` 45s), `120s` negative cache for missing Metrics Server (`ce:metrics404:`), Node cordon (`PATCH /nodes/{node_name}/cordon`), YAML apply (`POST /resources/apply`), deletion, and cache invalidation (`_invalidate_cluster_caches`); enrolled mode never bypasses live discovery/list checks. All connector read routes support `?refresh=true`.
    - **Live Pod Logs SSE**: `GET /api/kubernetes/{account_id}/{region}/{cluster_name}/logs/stream` (`pod_logs_stream`) streams `text/event-stream` (`event: log`, `: keepalive` every `15s`, `event: error`, `event: end`) bounded by `1800s` / `16 MiB`, while preserving `GET .../logs` for bounded snapshot reads.
    - **Pod Exec & Ephemeral Debug Containers**: `POST /pods/{namespace}/{pod}/ephemeral-containers` (`create_ephemeral_container`) validates `EphemeralContainerRequest` and strategic-merge-patches `/ephemeralcontainers`; `POST /pods/{namespace}/{pod}/exec-ticket` + `WS /pods/{namespace}/{pod}/exec` issue and atomically consume single-use tickets via `get_cache().pop_once(...)`.
  - `backend/toolbox.py`, `backend/toolbox_connector.py`, `backend/toolbox/pod_manifest.yaml`, `backend/k8s_ws.py`: Renders session Pods from `pod_manifest.yaml` with presets (`ubuntu-k8s-utils`, `alpine-k8s-utils`, `centos-k8s-utils`, `alpine-netshoot`, `k9s-k8s-utils`), optional `TESSERAK_TERMINAL_CUSTOM_IMAGE`, custom public images, live on-the-go pod/shell switching, dynamic per-session Kubernetes `Role`/`RoleBinding` or scoped `ClusterRole`/`ClusterRoleBinding` synthesis (`rbac_resources_json`) with parallel ServiceAccount/RBAC cleanup, `300s` idle expiry (`START_TIMEOUT_SECONDS = 900`), debounced WS activity writes (`_ACTIVITY_DB_DEBOUNCE_SECONDS = 10.0`, `_SESSION_SNAP_CACHE` `5s`), and hardened `relay_k8s_exec` (`ping_interval=20`, `ping_timeout=20`, `SHELL_EXITED` clean close frames, and `on_disconnect` flush).
  - `frontend/src/components/ClusterWorkspace/`: `api.ts` (`useClusterRead` retains stale `data` with `loading: true` on same-URL `revision` revalidations so `<PodTerminalTab />` stays mounted across `onPodUpdated` refreshes), `Capacity.tsx` (`KubernetesFleet` consuming `/api/kubernetes/fleet-summary` with `localStorage` SWR hydration and `404`/`405` legacy fallback), `ResourceExplorer.tsx` (`PodLogs` SSE stream consumer with `404`/`405` fallback and `PodTerminalTab` ephemeral container launcher + `SHELL_EXITED` handling), `TerminalSurface.tsx`, `TerminalDockContext.tsx` (leaf `IdleCountdownChip`), and `GlobalTerminalDrawer.tsx` (VS Code-style persistent bottom terminal drawer).
- **Configuration & Env Vars**:
  - Optional `REDIS_URL`: Enables `RedisCacheBackend` for shared connector caches and single-use WebSocket exec tickets (defaults to bounded in-memory LRU `InMemoryCacheBackend` when unset).
  - Optional `TESSERAK_DISABLE_BG_REFRESH=1`: Disables `ClusterOverviewRefresher` background summary polling (also automatically skipped when `TESSERAK_CLUSTER_ACCESS_FILE` is set).
  - Optional `TESSERAK_CLUSTER_ACCESS_FILE`, `TESSERAK_CLUSTER_BROKER_TOKEN_FILE`, `TESSERAK_TOOLBOX_ENROLLMENT_FILE`, `TESSERAK_TERMINAL_CUSTOM_IMAGE`.
- **Recent Updates**:
  - **2026-12-07:** Hardened `backend/cluster_access.py` with `_build_k8s_target_url` SSRF/path-traversal validation and `auth._is_valid_email_syntax`, updated `frontend/src/components/ClusterWorkspace/ResourceExplorer.tsx` (`localeCompare` sorting) and `TerminalDockContext.tsx` (explicit regex grouping).
  - **2026-12-06:** Enforced K8s RBAC across `cluster_access.py` and `cluster_explorer.py` (including `policy_fingerprint` in `_caller_scope`, `/api/kubernetes/fleet-summary`, Resource Browser/YAML apply, logs, exec tickets/WS `1008`, ephemeral debug, and node detail/cordon) and added dynamic Terminal Pod RBAC synthesis & cleanup (`rbac_resources_json`) in `backend/toolbox_connector.py`.
  - **2026-12-06:** Scoped `_caller_scope`, `create_pod_exec_ticket`, `pod_exec_ws` (`_build_access_for_org`, `_list_clusters_for_org`), and `_ACTIVE_FLEET_USERS` in `backend/cluster_explorer.py` by `org_id`, and isolated `useClusterRead` (`frontend/src/components/ClusterWorkspace/api.ts`) via `currentSwrOrg()`.
  - **2026-12-06:** Added unified `cache_backend.py` (`InMemoryCacheBackend` / optional `RedisCacheBackend` via `REDIS_URL`), per-thread boto3 & account connection pooling (`connections.py`, including `_LAST_BOTO3_CLIENT` auto-epoch rotation), caller-scoped Explorer caches + `120s` Metrics 404 negative cache + server-side `q` filtering, consolidated `GET /api/kubernetes/fleet-summary` + `ClusterOverviewRefresher` (`TESSERAK_DISABLE_BG_REFRESH`), SSE `GET .../logs/stream` (`PodLogs`), `POST .../pods/{namespace}/{pod}/ephemeral-containers` (`PodTerminalTab` + `useClusterRead` stale-data retention across `onPodUpdated`), `relay_k8s_exec` keepalives + `SHELL_EXITED` handling, debounced terminal activity persistence (`toolbox_connector.py`), `backend/test_cache_and_perf.py`, `backend/benchmark_workspace.py`, and `Workspace.test.tsx`.
  - **2026-12-05:** Fixed fleet discovery `StateManager.list_user_clusters`, added Auth0 OIDC/JWKS + verified-JWT caching (`backend/auth.py`), HTTP keep-alive EKS pooling, PostgreSQL `MetadataCacheRecord` + `localStorage` SWR caching (`swrCache.ts`, `ClusterWorkspace/{api.ts,Capacity.tsx}`, `App.tsx` sidebar state persistence), `500`-item connector summary pagination (`cluster_explorer.py`), paused `starting` pod idle countdown (`START_TIMEOUT_SECONDS = 900` in `toolbox_connector.py`), `xterm` `syncScrollArea` disposal guards (`TerminalSurface.tsx`), fixed-dimension `PieChart` (`ClusterHealth.tsx`), on-the-go terminal controls, and fixed VS Code-style bottom terminal drawer (`GlobalTerminalDrawer.tsx`, `ClusterToolbox.tsx`).
  - **2026-12-04:** Added initial scoped Kubernetes workspace URLs, fleet summaries, drill-downs, and enterprise enrollment toolbox scaffolding.

---

## Platform Overview Dashboard

- **Status**: Active
- **Purpose**: Aggregates real-time AWS connector health, discovered cloud resources, policy compliance score, guardrail approval alerts, and recent CI/CD deployments in a single control-plane overview.
- **Entrypoints & Implementation**:
  - `backend/tesserak_router.py`: `get_platform_overview` (`GET /api/overview`) builds integration, resource drift, compliance score, alert, and deployment summaries.
  - `frontend/src/pages/Dashboard.tsx`: Renders KPI cards, compliance telemetry, alert banners, and recent deployment cards at route `/overview` (with `/` and `/dashboard` redirecting to `/overview`).
- **Configuration & Usage**:
  - Supports `?refresh=true` on `GET /api/overview` and `x-user-email` header scoping.
- **Recent Updates**:
  - **2026-12-04**: Moved Platform Overview to dedicated route `/overview` so login (`/login`), registration (`/register`), and workspace landing (`/overview`) each have distinct browser URLs.
  - **2026-11-26**: Validated Overview rendering and metrics in `frontend/src/pages/OverviewAndClusters.test.tsx`.

---

## Authentication, SSO & Profile Management

- **Status**: Active
- **Purpose**: Supports Auth0 Universal Login SSO (including direct Google Workspace `google-oauth2`, GitHub `github`, and Enterprise SAML triggers), 6-digit OTP-verified Individual and Organization email/password registration and login, local workspace fallback in dev mode, and operator profile customization.
- **Entrypoints & Implementation**:
  - `backend/auth.py`: `get_configured_auth0_domain`, `get_configured_auth0_audience`, `_normalize_auth0_domain`, `_fetch_auth0_userinfo` (single-flight TTL/LRU-cached `OrderedDict` max `512` entries, `180s` TTL), `_email_from_userinfo` (including `{sanitized_nickname}@users.noreply.github.com` derivation from Auth0-verified `github|` + `nickname` fields), `require_auth_if_configured` (RS256 JWKS verification + `/userinfo` email enrichment when `AUTH0_AUDIENCE` is set, audience-less `/userinfo` verification fallback when only `AUTH0_DOMAIN` is set, and production-safe `HTTP 401` `"Authentication required. Please sign in to continue."`), `register_email_user`, `verify_email_registration_otp`, `resend_email_registration_otp`, `authenticate_email_user`, `issue_email_session_token`, `verify_email_session_token`, `get_user_profile`, `upsert_user_profile`.
  - `backend/cluster_access.py`: `_verified_principal`, `resume_cluster_access`, and `_connector_identity` resolve `auth.get_configured_auth0_domain()`, ignore `X-User-Email` unless `auth.is_dev_header_auth_enabled()` is `True`, and invoke `org_context.reconcile_legacy_sub_identity` when verified tokens contain both `sub` and `email`.
  - `backend/db.py`: `UserRecord` (`users`), `EmailVerificationRecord` (`email_verifications`).
  - `backend/tesserak_router.py`: `GET /api/auth/status` (`get_auth_config_status` reporting `auth0Configured`, `domainConfigured`, `audienceConfigured`, `devHeaderAuthEnabled`, and `mode`: `"auth0"` | `"dev-header"` | `"email-session"`), `POST /api/auth/email/register`, `POST /api/auth/email/verify-otp`, `POST /api/auth/email/resend-otp`, `POST /api/auth/email/login`, `GET /api/profile`, `PUT /api/profile`.
  - `frontend/src/auth/AuthContext.tsx` (`TesserakAuthProvider`, `useTesserakAuth`, `resolveAuth0Identity`, `orgsError` state, and fetch interceptor omitting `authorizationParams` from `getAccessTokenSilently` when `audience` is empty), `frontend/src/components/Auth/AuthPage.tsx`, `frontend/src/App.tsx` (post-auth welcome `Snackbar`), `frontend/src/pages/Profile.tsx` (`/profile`), `frontend/src/pages/Settings.tsx` (`/settings` `General & Auth0` status chips & identity alerts).
  - `frontend/src/utils/imageUtils.ts`: Client-side avatar compression (`compressImage`).
- **Configuration & Usage**:
  - Backend env vars (`backend/.env` / Docker Compose): `AUTH0_DOMAIN` (with fallback to `TESSERAK_AUTH0_DOMAIN`), `AUTH0_AUDIENCE` (with fallback to `TESSERAK_AUTH0_AUDIENCE`; omit to verify via `/userinfo` instead of local RS256 JWKS), `TESSERAK_SESSION_SECRET`, `TESSERAK_ALLOW_DEV_HEADER_AUTH` (`false` by default; fail closed on missing token unless explicitly opted in), optional `SMTP_HOST`, `SMTP_PORT`, `SMTP_USER`, `SMTP_PASSWORD`, `SMTP_FROM`, `SMTP_USE_TLS` (when `SMTP_HOST` is unset locally, registration exposes a `dev-preview` 6-digit OTP code; `AuthPage.tsx` uses `globalThis.crypto.getRandomValues` for local-offline fallback OTPs).
  - Frontend env vars (`frontend/.env` / Docker Compose): `TESSERAK_AUTH0_DOMAIN` / `REACT_APP_AUTH0_DOMAIN`, `TESSERAK_AUTH0_CLIENT_ID` / `REACT_APP_AUTH0_CLIENT_ID`, `TESSERAK_AUTH0_AUDIENCE` / `REACT_APP_AUTH0_AUDIENCE`.
- **Recent Updates**:
  - **2026-12-07**: Added Auth0 `/userinfo` verification parity (`_fetch_auth0_userinfo`, `_email_from_userinfo`) and `TESSERAK_AUTH0_DOMAIN` / `TESSERAK_AUTH0_AUDIENCE` fallback in `backend/auth.py` and `docker-compose.yml`, removed `TESSERAK_ALLOW_DEV_HEADER_AUTH` hints from unauthenticated `401` errors, gated `X-User-Email` behind `auth.is_dev_header_auth_enabled()` in `backend/cluster_access.py`, updated `GET /api/auth/status` (`devHeaderAuthEnabled`, `mode`), fixed audience-less `getAccessTokenSilently` calls in `frontend/src/auth/AuthContext.tsx`, and updated `Settings.tsx` `General & Auth0` status chips (`Backend JWT Verification Active`, `Backend Auth0 Verification Active`, `Backend Session Auth Active`, `Backend: Dev Header Mode`) and identity copy (`backend/test_auth_userinfo_parity.py`, `frontend/src/App.test.tsx`, `frontend/src/pages/Settings.test.tsx`).
  - **2026-12-07**: Enforced fail-closed auth by default (`is_dev_header_auth_enabled()` in `backend/auth.py` and `backend/org_context.py`, removing `X-User-Email` fallback when a verified JWT lacks `email`), pinned `TESSERAK_ALLOW_DEV_HEADER_AUTH: "false"` in `docker-compose.prod.yml`, replaced backtracking email regexes with `_is_valid_email_syntax()`, and switched offline OTP generation in `AuthPage.tsx` to `crypto.getRandomValues`.
  - **2026-12-04**: Added dedicated `/login` and `/register` (alias `/signup`) routes for `AuthPage.tsx` with tab-to-URL sync, deep-link preservation (`tesserakReturnTo`), Auth0 `appState.returnTo` / `onRedirectCallback` routing, and post-login redirect to `/overview`.
  - **2026-12-04**: Added `GitHub SSO` (`connection: 'github'`) alongside `Google SSO` and `Enterprise SAML` on `AuthPage.tsx`, plus `resolveAuth0Identity` in `AuthContext.tsx` to normalize GitHub `nickname`, avatar URLs, and private-email `@users.noreply.github.com` fallbacks.
  - **2026-11-28**: Added 6-digit OTP email verification (`POST /api/auth/email/verify-otp`, `/api/auth/email/resend-otp`), SMTP/dev-preview delivery, post-signup/sign-in success notifications in `App.tsx`, form reset on `Sign In` / `Create Account` tab switches, and fixed duplicate `loginWithLocal` clearing `localToken` in `Auth0SdkBridge`.
  - **2026-11-27**: Fixed Google/Auth0 SSO `avatarUrl` preservation and reactivity in `AuthContext.tsx`, `App.tsx`, and `Profile.tsx` when PostgreSQL profiles have an empty `avatarUrl`, with `referrerPolicy="no-referrer"` support.
  - **2026-11-26**: Switched shell routing in `frontend/src/App.tsx` to `BrowserRouter` and added `/profile` + `/settings` auth status panels showing live PostgreSQL and Auth0 state.

---

## Multi-Account AWS Connectors & Catalog Fallback

- **Status**: Active
- **Purpose**: Stores STS-validated AWS connectors (`access_key`, `iam_role`, `oidc_role`, `host_role`) per operator/workspace in PostgreSQL, resolves and caches temporary STS credentials, strictly resolves account-scoped API calls to the matching `account_id`, and supports optional platform read-only IAM credentials for global catalog lookups.
- **Entrypoints & Implementation**:
  - `backend/aws_oidc.py`: Built-in RS256 OIDC Identity Provider storing an encrypted RSA-2048 private key in `SettingRecord` (`aws_oidc_rsa_key_v1`), exposing OpenID discovery/JWKS (`get_openid_configuration`, `get_jwks_document`), localhost readiness evaluation (`get_oidc_issuer_url`, `is_oidc_ready`, `get_oidc_localhost_warning`, `get_oidc_issuer_status`), and dynamic token minting (`build_oidc_subject`, `mint_aws_web_identity_token` with `sub="org:<orgId>:aws:<accountId>"`, `aud="sts.amazonaws.com"`).
  - `backend/connections.py`: `ConnectionManager` (`resolve_credentials` / `resolve_credentials_sync` with `DurationSeconds=3600` caching, 300s auto-refresh, and dynamic `aws_oidc` minting fallback for `oidc_role`, `is_host_role_enabled()` fail-closed gating across validation/CRUD/resolution, `orgId` propagation, `update_connection`, `get_org_onboarding_metadata`, `get_assume_role_caller_identity`, `discover_eks_companion_roles_sync`, `test_connection_with_details`, `format_credential_hint`, `ConnectionPublic` / `to_public_connection`, `get_connection_for_account`, `get_platform_catalog_connection`, `get_catalog_connection`, `get_aws_client`, `get_boto_client` with `session_token` pooling, 60-second STS verification cache).
  - `backend/org_portability.py`: `export_org_bundle` / `import_org_bundle` (`tesserak.org.bundle/v1`) exporting/importing `authMethod`, `roleArn`, passphrase-encrypted or redacted `externalId`, `accountId`, `clusterRoleArn`, `nodeRoleArn`, and `permissionTier`, and marking `oidc_role`, redacted `iam_role`, and disabled `host_role` imports as `needs_credentials`.
  - `backend/templates/tesserak-aws-role.yml`: Parameterized IAM-only CloudFormation onboarding stack (`TrustMode`: `AssumeRole` | `OIDC`, `PermissionTier`: `FullManagement` | `EksAndNetworking` | `ReadOnlyAudit`, `ViewOnlyAccess` + `SecurityAudit`, dedicated `TesserakEKSClusterRole-${TesserakIdentifier}` / `TesserakEKSNodeGroupRole-${TesserakIdentifier}`, scoped `iam:PassRole`).
  - `backend/db.py`: `AwsConnectionRecord` (`auth_method`, `role_arn`, `external_id_enc`, `account_id`, `cluster_role_arn`, `node_role_arn`, `permission_tier` with synthetic `access_key` keys for non-key modes).
  - `backend/main.py` & `frontend/nginx.conf`: `_resolve_account_connection` enforces strict `account_id` matching across AWS networking/EKS endpoints (`GET /.well-known/openid-configuration`, `GET /.well-known/jwks.json`, `GET /api/aws/oidc/.well-known/*`, `GET /api/connections/onboarding-config`, `GET /api/connections/oidc-bundle`, `GET /api/connections/cloudformation-template`, `POST /api/connections/test`, `POST/GET /api/connections`, `PATCH/DELETE /api/connections/{connection_id}`, `GET /api/connections/status`, `GET /api/aws/regions/{account_id}`, `GET /api/aws/vpcs/{account_id}/{region}`, `GET /api/aws/zones/{account_id}/{region}`, `GET /api/aws/subnets/{account_id}/{region}/{vpc_id}`, `POST /api/vpc`, `/clusters*`), returning redacted `ConnectionPublic` payloads on connector CRUD endpoints and proxying `/.well-known/` to `http://backend:8000` in Nginx.
  - `frontend/src/components/Connectors/ConnectorForm.tsx`, `frontend/src/components/Connectors/ConnectorList.tsx`, & `frontend/src/pages/Integrations.tsx`: Guided multi-method AWS onboarding (`IAM Role (Recommended)` and `OIDC Keyless` with `GET /api/connections/onboarding-config`, `PermissionTier`, CloudFormation Quick-Create URL / `tesserak-aws-role.yml` download, copyable `aws cloudformation deploy` CLI, OIDC issuer/computed `sub` claim + localhost warning & static bundle `.json` download via `GET /api/connections/oidc-bundle`, `ExistingOidcProviderArn` / collapsible role overrides, and 5-second live auto-polling; `Access Keys (Direct)`; `Host / EC2 Instance Profile` gated by `hostRoleEnabled`), in-place `PATCH /api/connections/{id}` editing, auth-method/tier/account/credential-hint chips, and `<ConfirmDeleteDialog />` delete confirmation.
- **Configuration & Usage**:
  - Optional catalog fallback env vars (`backend/.env` / `backend/.env.example`): `TESSERAK_CATALOG_AWS_ACCESS_KEY_ID`, `TESSERAK_CATALOG_AWS_SECRET_ACCESS_KEY`, `TESSERAK_CATALOG_AWS_REGION`.
  - Optional `iam_role` base caller & CloudFormation onboarding env vars (`backend/.env.example`, `docker-compose.yml`, `.env.docker.example`): `TESSERAK_ASSUME_ROLE_ACCESS_KEY_ID`, `TESSERAK_ASSUME_ROLE_SECRET_ACCESS_KEY`, `TESSERAK_ASSUME_ROLE_SESSION_TOKEN`, `TESSERAK_DEFAULT_AWS_REGION`, `TESSERAK_CFN_TEMPLATE_S3_URL`, `TESSERAK_ENABLE_HOST_ROLE`, `TESSERAK_OIDC_ISSUER_URL`.
  - Optional OIDC web identity env vars for `oidc_role` overrides (when not using the built-in `aws_oidc` issuer): `AWS_WEB_IDENTITY_TOKEN_FILE`, `TESSERAK_OIDC_TOKEN_FILE`, `TESSERAK_OIDC_TOKEN`.
- **Recent Updates**:
  - **2026-12-06**: Added Phase 6 fail-closed `host_role` gating (`is_host_role_enabled()`), multi-method AWS connector export/import in `backend/org_portability.py` (encrypted/redacted `externalId`, `authMethod`, `roleArn`, companion roles, `permissionTier`, and `needs_credentials` on `oidc_role` org changes), explicit `PyJWT>=2.8.0` in `backend/requirements.txt`, Docker Compose env wiring (`docker-compose.yml`, `.env.docker.example`), `README.md` updates, and `Phase6HostGatingAndPortabilityTests` (`backend/test_aws_auth_methods.py`: `26` tests).
  - **2026-12-06**: Added Phase 5 Keyless OIDC Identity Provider (`backend/aws_oidc.py`), dynamic `oidc_role` token minting & `orgId` propagation (`backend/connections.py`, `backend/integrations_service.py`, `backend/pipelines_service.py`), public `/.well-known/*` & `/api/aws/oidc/.well-known/*` discovery endpoints + `GET /api/connections/oidc-bundle` + OIDC fields on `onboarding-config` (`backend/main.py`, `frontend/nginx.conf`, `backend/.env.example`), `OIDC Keyless` onboarding + localhost bundle download & CLI/ARN guards in `ConnectorForm.tsx`, and Phase 5 tests in `backend/test_aws_auth_methods.py` and `ConnectorForm.test.tsx`.
  - **2026-12-06**: Added Phase 4 frontend guided multi-method AWS onboarding (`ConnectorForm.tsx` with `IAM Role (Recommended)`, `Access Keys (Direct)`, `hostRoleEnabled`-gated `Host / EC2 Instance Profile`, `PermissionTier`, CloudFormation stack launch/download + CLI command, collapsible overrides, and 5s live auto-polling), enhanced `ConnectorList.tsx` chips + `<ConfirmDeleteDialog />`, and `PATCH /api/connections/{id}` in-place edit/refresh in `Integrations.tsx` (`ConnectorForm.test.tsx`).
  - **2026-12-06**: Added Phase 3 CloudFormation onboarding template (`backend/templates/tesserak-aws-role.yml`), base `sts:AssumeRole` caller resolution, per-org encrypted `SettingRecord` onboarding metadata (`get_org_onboarding_metadata`), companion role auto-discovery (`TesserakEKSClusterRole-*` / `TesserakEKSNodeGroupRole-*`), `GET /api/connections/onboarding-config`, `GET /api/connections/cloudformation-template`, `PATCH /api/connections/{connection_id}`, `ConnectionPublic` redaction across `/api/connections*`, and enriched `/api/connections/test` & `/api/connections/status` payloads (`backend/connections.py`, `backend/main.py`, `backend/test_aws_auth_methods.py`).
  - **2026-12-06**: Propagated STS `SessionToken` / `aws_session_token` / `AWS_SESSION_TOKEN` / `X-Amz-Security-Token` across `main.py` (`_pooled_boto_client`, `_create_eks_cluster_sync`/`_create_nodegroup_sync` `clusterRoleArn`/`nodeRoleArn` defaults, `_endpoint_cache_scope`), `cluster_access.py` (`_DESCRIBE_CACHE` `_connector_identity_key`, `_list_connector_clusters`, `_build_connector_connection`), `pipelines_service.py` (`build_eks_cli_env`, `_write_eks_kubeconfig`, `_cli_env` ambient session-token isolation, `list_deployable_clusters`), `resources_service.py` (`_aws_session`, bounded `_thread_client` session-token digest keying), `integrations_service.py` & `tesserak_router.py` (`useActiveConnector: True` dynamic inheritance & per-`authMethod` connector formatting), and `cluster_explorer.py` (`_caller_scope`), verified in `backend/test_aws_auth_methods.py` (`16` tests).
  - **2026-12-06**: Added Phase 1 multi-method AWS credential foundation (`access_key`, `iam_role`, `oidc_role`, `host_role`), `AwsConnectionRecord` schema & idempotent migrations, `ResolvedAwsCredentials` STS caching/auto-refresh, `session_token` boto3 pooling, `ConnectionPublic` secret redaction, and `update_connection` (`backend/db.py`, `backend/connections.py`, `backend/test_aws_auth_methods.py`).
  - **2026-11-27**: Added `get_connection_for_account`, `_resolve_account_connection`, and `TESSERAK_CATALOG_AWS_*` fallback tested in `backend/test_fixes.py` (`test_account_scoped_connector_lookup_and_platform_catalog_fallback`).

---

## Amazon EKS Launch Wizard & Hybrid Catalog Cache

- **Status**: Active
- **Purpose**: Guided 4-step EKS cluster creation wizard covering access control, VPC/subnet networking, production deletion protection, IPv4/IPv6 CIDR configuration, managed node groups, and add-on compatibility using hybrid memory + PostgreSQL caching.
- **Entrypoints & Implementation**:
  - `frontend/src/pages/CreateCluster.tsx` (`/create-cluster`) orchestrates `ClusterBasicDetails.tsx`, `ClusterEnvironment.tsx`, `ClusterAddons.tsx`, and `ClusterPreview.tsx`.
  - `frontend/src/components/CreateCluster/InstanceTypeSelect.tsx`: Searchable AMI-compatible EC2 selector displaying vCPU, memory (GiB), architecture, and GPU badges; separates `inputText` state (`isEditingRef`) from `selectedOption` for complete clearing (`""`) and prefix-first ranking.
  - `frontend/src/components/CreateCluster/NumericCountField.tsx`: Free-typing integer input for min/desired/max node sizing with blur clamping.
  - `backend/main.py` & `backend/db.py`: `AwsCatalogCacheRecord` (`aws_catalog_cache`), `_get_cached_ec2_catalog_only`, `_warm_ec2_instance_catalog`, `GET /api/aws/eks-versions`, `GET /api/aws/addon-versions/{eks_version}`, `GET /api/aws/eks-ami/{account_id}/{region}`, `GET /api/aws/eks-instance-types/{account_id}/{region}`, `POST /clusters`.
- **Configuration & Usage**:
  - Optional backend env defaults: `EKS_CLUSTER_ROLE_ARN`, `EKS_NODE_ROLE_ARN`, `SUBNET_IDS`.
  - Supports `bootstrapClusterCreatorAdminPermissions`, `authenticationMode` (`API_AND_CONFIG_MAP` / `API` / `CONFIG_MAP`), `deletionProtection` (prod environment), `ipFamily` (`ipv4`/`ipv6`), and `serviceIpv4Cidr`.
- **Recent Updates**:
  - **2026-11-27**: Fixed `InstanceTypeSelect` clearing and complete prefix/substring search, added cache-only catalog serving (`refresh=false`) without AWS auth, and verified in `CreateClusterWizard.test.tsx`.
  - **2026-11-26**: Enlarged `ClusterEnvironment` modal (`maxWidth="lg"`), added `NumericCountField`, hid already-selected subnets (`filterSelectedOptions`), and persisted EC2 catalogs in `aws_catalog_cache`.

---

## EKS Cluster Inventory, Reconciliation & Deep Inspector

- **Status**: Active
- **Purpose**: Tracks managed EKS clusters across AWS accounts with 60-second background reconciliation, sync-drift detection, 7-day soft-delete audit retention, managed node group CRUD/scaling, and live Kubernetes node + paginated pod inspection.
- **Entrypoints & Implementation**:
  - `frontend/src/pages/Clusters.tsx` (`/clusters`), `ClusterListManager.tsx`, `ClusterTable.tsx`, `ClusterHealth.tsx` (Recharts status donut).
  - `frontend/src/pages/ClusterDetails.tsx` (`/clusters/:clusterName`): Tabs `Overview & Config`, `Compute & Add-ons`, `Networking`, `Observability & Access`, `Update & State History`, and `Tags`.
  - `frontend/src/components/Clusters/NodeDetailsDialog.tsx`: Clickable node inspection modal showing EC2/K8s metadata and paginated pods (`10` pods/page), with clickable pod rows linking into `PodDetailsDialog`.
  - `frontend/src/components/Clusters/NodeGroupDetailsDialog.tsx`: Clickable AWS EKS node group inspector modal with configuration summary banner and tabs for `Details` (ARN, ASG, Role IAM ARN, Public/Private subnets, SSH, auto-repair), `Nodes`, `Health issues`, `Kubernetes labels`, `Update config`, `Kubernetes taints`, `Update history`, and `Tags`.
  - `frontend/src/components/Clusters/PodDetailsDialog.tsx`: Clickable Kubernetes pod inspector with Structured view / Raw JSON toggle, expandable Container & Init Container accordions, Conditions, auto-refreshing (`5s`) live Kubernetes Events (`GET /clusters/{cluster_name}/pods/{namespace}/{pod_name}/events`), Volumes, Labels, and confirmation-guarded Restart Pod & Delete Pod actions.
  - `frontend/src/components/Clusters/AddOnDetailsDialog.tsx`: Clickable AWS EKS & Community/Helm add-on details modal showing AWS add-on config/ARN/health/pods and live Helm status, `NOTES.txt`, install stdout/stderr logs, namespace pods & Kubernetes events, Services/Ingresses, Domain & Access guides, custom `values.yaml` editor with presets, and confirmation-guarded Helm uninstall.
  - `backend/main.py`: `_list_clusters_sync` (`DELETED_CLUSTER_RETENTION_DAYS = 7`, live `nodeGroups` comparison, `stateDifferences`), `sync_cluster_state` (`POST /clusters/{cluster_name}/sync`), `install_community_addon` / `_install_community_addon_sync` (per-release locked Helm installer with `_clear_stuck_helm_release` recovery & custom `--values`), `POST/GET/DELETE /clusters/{cluster_name}/community-addons*`, `_fetch_pod_events_sync` (`GET /clusters/{cluster_name}/pods/{namespace}/{pod_name}/events`), `_get_cluster_details_sync` (AWS + Helm add-ons, EC2/K8s nodes, pods), `_fetch_k8s_runtime_sync`, `_extract_pod_summary`, `_merge_nodes_and_compute_allocations`, `_kubectl_pod_action_sync`, `GET/POST/DELETE /clusters*`, nodegroups & pod actions.
  - `backend/state_manager.py` & `backend/state_management.py`: Local cluster snapshot persistence (`nodeGroups` + `communityAddons` synced on `record_state_change`) and live AWS EKS state checks.
- **Configuration & Usage**:
  - Requires AWS credentials scoped to the target cluster account, plus `kubectl` and `helm` installed for live node/pod telemetry, pod actions, and community add-on installation.
- **Recent Updates**:
  - **2026-11-28**: Parallelized and cached `GET /clusters/{cluster_name}/community-addons/{addon_id}/details` (`_get_cluster_endpoint_info`, `ThreadPoolExecutor`), added SWR + progress feedback in `AddOnDetailsDialog.tsx`, stripped `USER-SUPPLIED VALUES:` header from editable `values.yaml`, and scoped Pods/Services/Ingresses/Events strictly to the selected Helm add-on (`_k8s_item_matches_release`, `matchesCommunityAddonPod`).
  - **2026-11-28**: Separated `uninstallingAddonIds` from `installingAddonIds` (`ClusterDetails.tsx`, `AddOnDetailsDialog.tsx`), closed uninstall confirmation immediately to keep the details modal open on `Install Logs & Events`, and persisted Helm uninstall traces in `history` via `_latest_addon_history_entry` / `_uninstall_community_addon_sync` (`backend/main.py`).
  - **2026-11-27**: Fixed `cluster-proportional-autoscaler` default `options.target=deployment/coredns`, added per-release Helm locking & `pending-install`/`pending-upgrade` recovery, per-add-on loading map (`installingAddonIds`), clickable `AddOnDetailsDialog.tsx` (`values.yaml`, logs, events, domain hints, uninstall), and live `5s`-polled Pod Events in `PodDetailsDialog.tsx`.
  - **2026-11-27**: Fixed false `Needs Sync` (`node_group_count_mismatch`) drift comparison & `EKS State Health` donut classification (`Clusters.tsx`, `ClusterTable.tsx`), and replaced community add-on stub with real Helm installation + `ClusterDetails` Community/Helm Add-ons UI (`backend/main.py`, `ClusterDetails.tsx`).
  - **2026-11-27**: Added `Public`/`Private` Worker Subnet badges in Add Node Group, clickable `NodeGroupDetailsDialog`, clickable `PodDetailsDialog`, and confirmation-guarded Pod Restart/Delete endpoints (`ClusterDetails.test.tsx`, `backend/test_fixes.py`).
  - **2026-11-26**: Enforced 7-day UTC-safe deleted-cluster retention (`test_deleted_cluster_retained_under_7_days_and_removed_after_7_days`) and added paginated `NodeDetailsDialog` (`ClusterDetails.test.tsx`).

---

## Live AWS Cloud Resources & Drift Remediation

- **Status**: Active
- **Purpose**: Discovers live AWS S3 buckets, SQS queues, ElastiCache Redis clusters, and RDS instances, provisions resources via blueprints, checks encryption/public-access drift, and triggers one-click remediation.
- **Entrypoints & Implementation**:
  - `frontend/src/pages/CloudResources.tsx` (`/resources`, alias `/infrastructure` -> `Infrastructure.tsx`).
  - `backend/resources_service.py`: `discover_live_aws_resources` (paginated S3/SQS newest-first discovery), `execute_aws_provision`, `execute_aws_reconcile`, `execute_aws_delete`.
  - `backend/tesserak_router.py`: `GET /api/resources`, `POST /api/resources`, `POST /api/resources/{resource_id}/drift-check`, `DELETE /api/resources/{resource_id}`.
- **Configuration & Usage**:
  - `POST /api/resources` evaluates active guardrail rules (encryption, public access, sovereignty regions, FinOps monthly cost ceiling) before calling AWS APIs.
- **Recent Updates**:
  - **2026-11-26**: Switched S3 listing to paginated full discovery sorted newest-first (`test_scan_s3_handles_more_than_15_paginated_buckets_and_sorts_newest` and `PipelinesAndCloudResources.test.tsx`).

---

## GitOps CI/CD Pipelines Runner

- **Status**: Active
- **Purpose**: Verifies Git remotes (`git ls-remote`), clones repositories, runs optional Docker builds, scans Kubernetes manifests against active guardrails, deploys via `kubectl apply`, verifies pod rollout readiness, and cleans up cluster workloads when deleted.
- **Entrypoints & Implementation**:
  - `frontend/src/pages/Pipelines.tsx` (`/pipelines`): Live execution progress, sticky Hide/Show Logs toggle across polling cycles, run history pills, and deletion dialog with optional cluster cleanup toggle.
  - `backend/pipelines_service.py`: `verify_git_remote`, `list_deployable_clusters`, `_scan_k8s_manifests`, `build_eks_kubeconfig_yaml`, `_verify_cluster_rollout` (`kubectl rollout status` Stage 5 wait), `cleanup_pipeline_deployments_sync`, `run_pipeline_async`.
  - `backend/tesserak_router.py`: `GET /api/cluster-targets`, `GET /api/pipelines`, `POST /api/pipelines`, `POST /api/pipelines/{pipeline_id}/trigger`, `DELETE /api/pipelines/{pipeline_id}` (`cleanup_cluster: bool = True`).
- **Configuration & Usage**:
  - Requires `git`, `docker`, `aws`, and `kubectl` on `PATH` for live execution.
- **Recent Updates**:
  - **2026-11-26**: Added Stage 5 `kubectl rollout status` wait + warning event capture, sticky log toggle fix, and automatic Kubernetes workload cleanup on pipeline delete (`backend/test_fixes.py`, `PipelinesAndCloudResources.test.tsx`).

---

## Policy Guardrails & Approval Workflows

- **Status**: Active
- **Purpose**: Enforces organizational security, region sovereignty, deletion locks, and FinOps cost ceilings on resource requests and EKS clusters, routing over-threshold provisions to an approval queue.
- **Entrypoints & Implementation**:
  - `frontend/src/pages/Guardrails.tsx` (`/guardrails`, alias `/security` -> `Security.tsx`): Tabs `Policy Rules`, `Live AWS Audit Findings`, and `Approval Queue`.
  - `backend/resources_service.py`: `run_live_guardrail_audit`, `_scan_eks_guardrails_sync`.
  - `backend/tesserak_router.py`: `GET /api/guardrails`, `POST /api/guardrails/rules`, `PATCH /api/guardrails/rules/{rule_id}`, `POST /api/approvals/{approval_id}/decision`.
- **Configuration & Usage**:
  - Built-in rule enforcement in `POST /api/resources` and `DELETE /api/resources/{resource_id}` (`gr-encryption`, `gr-public-access`, `gr-region-allowlist`, `gr-cost-ceiling`, `gr-prod-delete-lock`).
- **Recent Updates**:
  - **2026-11-25**: Migrated guardrail rules, audit state, and approval records to PostgreSQL (`GuardrailRuleRecord`, `ApprovalRecord`, `PendingResourceRecord`).

---

## Third-Party Integrations Hub

- **Status**: Active
- **Purpose**: Connects and health-checks external cloud, SCM (GitHub/GitLab/Bitbucket), container registries, secrets managers, DNS providers, and raw AWS IAM accounts.
- **Entrypoints & Implementation**:
  - `frontend/src/pages/Integrations.tsx` (`/integrations`, alias `/connectors` -> `Connectors.tsx`): Category tabs (`All`, `Cloud Providers`, `Source Control (SCM)`, `Registries`, `Secrets & KMS`, `DNS & Edge`, `AWS IAM Raw`).
  - `backend/integrations_service.py`: `verify_integration_credentials`, `http_json_request`, `mask_secret`.
  - `backend/tesserak_router.py`: `GET/POST /api/integrations`, `POST /api/integrations/{integration_id}/test`, `DELETE /api/integrations/{integration_id}`.
- **Configuration & Usage**:
  - Credentials are encrypted at rest via `DatabaseManager.encrypt_json` before storage in `IntegrationRecord`.
- **Recent Updates**:
  - **2026-12-06**: Updated `integrations_service.py` (`verify_integration_credentials`) and `tesserak_router.py` (`IntegrationCreate.useActiveAws`, `test_integration`, `_load_aws_connectors_as_integrations`) to dynamically resolve temporary/role credentials via `useActiveConnector: True` without storing ephemeral keys, and format `scope`/`credentialHint` cleanly per `authMethod`.
  - **2026-11-26**: Added confirmation dialogs (`ConfirmDeleteDialog`) before deleting integrations or AWS IAM connectors.

---

## PostgreSQL Persistence & Encrypted Secrets

- **Status**: Active
- **Purpose**: Stores workspaces, memberships, users, per-org envelope-encrypted AWS/tool credentials, cluster states, guardrails, approvals, pipelines, terminal sessions, and AWS catalog caches in PostgreSQL with Fernet encryption.
- **Entrypoints & Implementation**:
  - `backend/db.py`: `DatabaseManager` and ORM models (`OrganizationRecord`, `OrgMembershipRecord`, `OrgInviteRecord`, `OrgGroupRecord`, `OrgGroupMemberRecord`, `OrgAccessPolicyRecord`, `OrgPolicyBindingRecord`, `SettingRecord`, `AwsCatalogCacheRecord`, `MetadataCacheRecord`, `UserRecord`, `EmailVerificationRecord`, `AwsConnectionRecord`, `ClusterStateRecord`, `IntegrationRecord`, `GuardrailRuleRecord`, `ApprovalRecord`, `PendingResourceRecord`, `PipelineRecord`).
  - Per-org envelope encryption (`enc:v2:`): `OrganizationRecord.dek_enc` stores each workspace's Fernet Data Encryption Key wrapped by the platform master key (`TESSERAK_SESSION_SECRET` / `AppSettings["session_secret"]`), and `encrypt_org_str`/`decrypt_org_str`/`encrypt_org_json`/`decrypt_org_json` encrypt tenant secrets with `enc:v2:` while falling back cleanly for legacy `enc:v1:` records.
  - `DatabaseManager.migrate_legacy_user_tenants()`: Idempotent startup migration adding `org_id` + indexes across tenant tables, creating personal/organization workspaces for legacy users, backfilling `org_id`, re-encrypting `enc:v1:` secrets to `enc:v2:`, and migrating unique/PK constraints cleanly on both PostgreSQL and SQLite.
  - `backend/migrate_json_to_pg.py`: One-time migration script for legacy local JSON files.
- **Configuration & Usage**:
  - Configured via required `DATABASE_URL` env var (startup raises `RuntimeError` if unset) and optional `TESSERAK_SESSION_SECRET`.
- **Recent Updates**:
  - **2026-12-07**: Removed hardcoded local PostgreSQL password fallbacks from `backend/db.py`, `.env.docker.example`, and `backend/.env.example`, and migrated all SQLAlchemy/service timestamps to UTC-aware `datetime.now(timezone.utc)`.
  - **2026-12-06**: Added 5 Phase 3 RBAC/invite ORM tables (`OrgInviteRecord`, `OrgGroupRecord`, `OrgGroupMemberRecord`, `OrgAccessPolicyRecord`, `OrgPolicyBindingRecord`) in `backend/db.py` and `rbac_resources_json` on `ConnectorSessionRecord` in `backend/toolbox_connector.py`.
  - **2026-12-06**: Added `OrganizationRecord`, `OrgMembershipRecord`, indexed `org_id` scoping across all tenant tables, `enc:v2:` per-org DEK helpers, and `migrate_legacy_user_tenants()` in `backend/db.py` (tested in `backend/test_multitenant_orgs.py`).
  - **2026-11-26**: Added `AwsCatalogCacheRecord` (`aws_catalog_cache`) for cross-restart EC2 instance catalog persistence.

---

## Clean URL Routing & Global Safety Confirmations

- **Status**: Active
- **Purpose**: Provides hashtag-free `BrowserRouter` navigation with dynamic document titles, unified Obsidian Black / Crisp White / Electric Blue theming, and double-check delete modals across every destructive action.
- **Entrypoints & Implementation**:
  - `frontend/src/App.tsx`: `obsidianBlueTheme`, `ROUTE_TITLES`, `Layout`, `AppShell` using `BrowserRouter` (`Router`).
  - `frontend/src/config/api.ts`: `getApiBaseUrl`, `apiUrl`, `isBackendApiRequest`, and `getApiDisplayOrigin` resolve `REACT_APP_API_URL` (or runtime `window.__TESSERAK_CONFIG__.API_URL`), fall back to same-origin relative URLs on remote/tunneled hostnames (paired with `frontend/package.json` `"proxy": "http://localhost:8000"`), and default to `http://localhost:8000` on localhost.
  - `backend/main.py`: `get_cors_settings` configures `CORSMiddleware` from `CORS_ALLOWED_ORIGINS`, `FRONTEND_URL`, and `CORS_ALLOW_ORIGIN_REGEX`.
  - `frontend/src/components/ConfirmDeleteDialog.tsx`: Shared destructive confirmation dialog used on cluster, nodegroup, pipeline, cloud resource, integration, and AWS connector deletions.
  - `frontend/src/utils/swrCache.ts`, `dateUtils.ts`, `regionMapping.ts`: Shared client caching, UTC/local formatting, and AWS region display helpers.
- **Configuration & Usage**:
  - Keep MUI dependencies pinned to v5 (`@mui/material` `^5.16.14`, `@mui/lab` `^5.0.0-alpha.173`, installed with `--legacy-peer-deps`).
  - Optional env vars: `REACT_APP_API_URL` (`frontend/.env`), `CORS_ALLOWED_ORIGINS`, `FRONTEND_URL`, `CORS_ALLOW_ORIGIN_REGEX` (`backend/.env`).
- **Recent Updates**:
  - **2026-12-06**: Added runtime configuration injection (`frontend/public/runtime-config.js`, `frontend/public/index.html`, `Window.__TESSERAK_CONFIG__`, and `getRuntimeAuth0Config` in `frontend/src/config/api.ts` consumed dynamically by `frontend/src/auth/AuthContext.tsx`) so container images resolve `API_URL` and Auth0 settings at boot without rebuilding.
  - **2026-12-04**: Gave every screen its own explicit route (`/login`, `/register`, `/overview`, `/clusters`, `/resources`, `/pipelines`, `/guardrails`, `/integrations`, `/settings`, `/profile`) with automatic root/auth redirects and deep-link restoration.
  - **2026-12-03**: Added collapsible `68px` mini-icon rail in `App.tsx` (`renderDrawerContent`) with hover tooltips so collapsed sidebars still provide one-click icon navigation across every route, and made brand logos (`AppBar`/drawer) and header quick-links directly clickable.
  - **2026-11-29**: Eliminated all hardcoded `http://localhost:8000` frontend calls and hardcoded `http://localhost:3000` CORS origin checks in `backend/main.py` so VS Code DevTunnels, forwarded ports, and custom hosts work seamlessly.
  - **2026-11-26**: Migrated `App.tsx` and test suites from `HashRouter` to `BrowserRouter` and enforced `<ConfirmDeleteDialog />` across all delete flows.

---

## Docker & Public HTTPS Containerized Deployment

- **Status**: Active
- **Purpose**: Packages Tesserak (`postgres`, optional `redis`, `backend`, `frontend`, and production `caddy` TLS overlay) for single-command local and public HTTPS cloud VM deployment with runtime environment configuration, multi-arch CLI tooling, automatic Let's Encrypt HTTPS (`Caddyfile`), and a same-origin Nginx reverse proxy supporting REST, SSE, OIDC discovery, and WebSockets.
- **Entrypoints & Implementation**:
  - `docker-compose.yml`, `docker-compose.prod.yml`, `Caddyfile`, & `.env.docker.example`: Defines `postgres` (`postgres:16-alpine`, required `${POSTGRES_PASSWORD:?Set POSTGRES_PASSWORD in .env}`, `tesserak_pgdata` volume, `pg_isready` healthcheck), optional `redis` (`redis:7-alpine` under `profiles: ["scale"]`, `redis-cli ping` healthcheck), `backend` (`${BACKEND_BIND_ADDR:-0.0.0.0}:${BACKEND_PORT:-8000}:8000`, `TESSERAK_ALLOW_DEV_HEADER_AUTH` defaulting `false`), `frontend` (`${FRONTEND_BIND_ADDR:-0.0.0.0}:${FRONTEND_PORT:-3000}:8080`), and optional production `caddy` (`caddy:2-alpine` exposing `80`/`443` with persistent `tesserak_caddy_data` / `tesserak_caddy_config` volumes, `flush_interval -1`, and `reverse_proxy frontend:8080`, plus `TESSERAK_ALLOW_DEV_HEADER_AUTH: "false"` on `backend`).
  - `.dockerignore`: Excludes `node_modules`, `.venv`/`venv`, `__pycache__`, `frontend/build`, `.git`, media files, `.DS_Store`, and secret `.env` files while keeping `.env*.example` templates.
  - `backend/Dockerfile` & `backend/requirements.txt`: Multi-arch (`amd64`/`arm64`) `python:3.12-slim` image downloading `kubectl`, `helm`, and `aws` CLI v2 over `curl --proto '=https' --tlsv1.2` and installing exact-pinned Python dependencies (`fastapi==0.128.8`, `uvicorn==0.39.0`, `boto3==1.29.0`, `sqlalchemy==2.0.59`, `psycopg2-binary==2.9.13`, `redis==5.3.1`, etc.), running `uvicorn main:app` as non-root `tesserak` (`uid 10001`) with an `/api/auth/status` healthcheck.
  - `frontend/Dockerfile`, `frontend/nginx.conf`, `frontend/docker-entrypoint.sh`: Multi-stage `node:20-alpine` (`npm ci --ignore-scripts --legacy-peer-deps`) -> `nginxinc/nginx-unprivileged:1.27-alpine` (non-root `USER 101`, `listen 8080`). `docker-entrypoint.sh` writes JSON-escaped `window.__TESSERAK_CONFIG__` (`API_URL`, `AUTH0_DOMAIN`, `AUTH0_CLIENT_ID`, `AUTH0_AUDIENCE`) into `/usr/share/nginx/html/runtime-config.js` (served with `Cache-Control: no-store, no-cache, must-revalidate`). `nginx.conf` proxies `/.well-known/` and `/api/` to `http://backend:8000`, disambiguates `/clusters` HTML navigation (`$spa_route = "GHNA"`) from API calls, preserves `X-Forwarded-Proto` (`$forwarded_proto`) + `X-Forwarded-Host`, and enables `Upgrade`/`Connection`, `X-Org-Id`/`X-User-Email` headers, and unbuffered `3600s` SSE/WebSocket streaming.
  - `frontend/public/runtime-config.js`, `frontend/public/index.html`, `frontend/src/config/api.ts`, `frontend/src/auth/AuthContext.tsx`: Loads `/runtime-config.js` before the SPA bundle and resolves `API_URL` and `getRuntimeAuth0Config()` dynamically at runtime with `REACT_APP_*` fallback.
- **Configuration & Usage**:
  - Local HTTP quickstart: `cp .env.docker.example .env && docker compose up -d --build` after setting `POSTGRES_PASSWORD` in `.env` (or `docker compose --profile scale up -d --build` with `REDIS_URL=redis://redis:6379/0`).
  - Public HTTPS launch (`Caddyfile` + `docker-compose.prod.yml`): set `FRONTEND_BIND_ADDR=127.0.0.1`, `BACKEND_BIND_ADDR=127.0.0.1`, `POSTGRES_PASSWORD`, `TESSERAK_SESSION_SECRET`, `DOMAIN`, `ACME_EMAIL`, `FRONTEND_URL`, `CORS_ALLOWED_ORIGINS`, and `TESSERAK_OIDC_ISSUER_URL`, then run `docker compose -f docker-compose.yml -f docker-compose.prod.yml up -d --build`.
  - Key env vars: `FRONTEND_PORT`, `BACKEND_PORT`, `FRONTEND_BIND_ADDR`, `BACKEND_BIND_ADDR`, `DOMAIN`, `ACME_EMAIL`, `POSTGRES_DB`, `POSTGRES_USER`, `POSTGRES_PASSWORD`, `TESSERAK_SESSION_SECRET`, `TESSERAK_ALLOW_DEV_HEADER_AUTH`, `REDIS_URL`, `CORS_ALLOWED_ORIGINS`, `FRONTEND_URL`, `TESSERAK_API_URL`, `TESSERAK_AUTH0_DOMAIN`, `TESSERAK_AUTH0_CLIENT_ID`, `TESSERAK_AUTH0_AUDIENCE`, `AUTH0_DOMAIN`, `AUTH0_AUDIENCE`.
- **Recent Updates**:
  - **2026-12-07**: Cross-wired `TESSERAK_AUTH0_DOMAIN` / `TESSERAK_AUTH0_AUDIENCE` into `backend` (`AUTH0_DOMAIN`, `AUTH0_AUDIENCE`) and `frontend` in `docker-compose.yml` and documented unified Auth0 configuration and `/userinfo` fallback behavior in `.env.docker.example`.
  - **2026-12-07**: Hardened container builds and runtime config (`nginxinc/nginx-unprivileged:1.27-alpine` on port `8080`, `npm ci --ignore-scripts --legacy-peer-deps`, TLS 1.2+ `curl` downloads, exact-pinned `backend/requirements.txt`, required `POSTGRES_PASSWORD`, and `TESSERAK_ALLOW_DEV_HEADER_AUTH: "false"` in `docker-compose.prod.yml`).
  - **2026-12-06**: Added `Caddyfile` and `docker-compose.prod.yml` automatic Let's Encrypt HTTPS overlay, parameterized `FRONTEND_BIND_ADDR`/`BACKEND_BIND_ADDR` in `docker-compose.yml`, and updated `frontend/nginx.conf` to preserve `X-Forwarded-Proto` (`$forwarded_proto`) & `X-Forwarded-Host` behind Caddy.
  - **2026-12-06**: Added Phase 1 Docker Compose packaging, multi-arch backend/frontend Dockerfiles, Nginx SSE/WebSocket/SPA reverse proxy, and `/runtime-config.js` startup injection.

---

## Multi-Tenant Organizations & Workspace Portability

- **Status**: Active
- **Purpose**: Isolates platform workspaces (`personal` and `organization`) by indexed `org_id`, protects each organization's secrets with a dedicated wrapped Fernet DEK (`enc:v2:`), injects `X-Org-Id` across API requests, namespaces browser SWR caches (`${userEmail}::${orgId}::${key}`), and enables passphrase-protected `tesserak.org.bundle/v1` workspace export/import across clusters.
- **Entrypoints & Implementation**:
  - `backend/db.py` & `backend/auth.py`: `OrganizationRecord`, `OrgMembershipRecord`, `ensure_user_workspace`, `auth.ensure_user_workspace_for_email` (auto-provisions personal/organization workspaces on OTP verification and profile upsert), `get_org_fernet` / `encrypt_org_str` / `decrypt_org_str`, and `migrate_legacy_user_tenants()`.
  - `backend/org_context.py`: `TenantContext`, `resolve_caller_email` (invoking `reconcile_legacy_sub_identity` when verified tokens supply both `<provider>|...` `sub` and `email`), `reconcile_legacy_sub_identity` (`_reencrypt_org_secret`, `clear_reconciled_sub_cache`), `resolve_tenant_context` (`403` on non-member `X-Org-Id`), `seed_default_guardrails`, and `/api/orgs` CRUD (`GET /api/orgs`, `POST /api/orgs`, `PATCH /api/orgs/{org_id}`, `DELETE /api/orgs/{org_id}`).
  - `backend/org_portability.py`: `export_org_bundle` (`POST /api/orgs/{org_id}/export`, owner-only, PBKDF2-HMAC-SHA256 `600,000` iterations + `bundle:v1:` secrets when `includeSecrets=true`, `[REDACTED]` otherwise), `import_org_bundle` (`POST /api/orgs/import`, creates new `org_id` + wrapped DEK, auto-suffixes colliding slugs, remaps `IntegrationRecord`/`PendingResourceRecord`/RBAC IDs, clears redacted credentials to `needs_credentials`), and CLI `python -m org_portability import <bundle.json>`.
  - Backend tenant scoping: `connections.py` (`_ACCOUNT_CONN_CACHE` keyed by `(engine_id, org_id, account_id)` and `_sts_cache` keyed by `(accessKey, _secret_digest(secretKey), region)`), `state_manager.py`, `integrations_service.py` (`verify_integration_credentials` AWS IAM inheritance scoped by `org_id`), `resources_service.py` (`_DISCOVERY_CACHE`, `_GUARDRAIL_AUDIT_CACHE`), `pipelines_service.py`, `cluster_access.py` (`_resolve_connector_org_id`, `_FLEET_CACHE`, `MetadataCacheRecord`, verified JWT `claim_email` priority in `_connector_identity`), `cluster_explorer.py` (`_caller_scope`, `pod_exec_ws`, `_ACTIVE_FLEET_USERS` recorded in `cluster_summary` with `org_id`), `toolbox_connector.py` (`ConnectorSessionRecord.org_id`), `tesserak_router.py`, and `main.py` (`_CLUSTER_LIST_CACHE`, `_EKS_META_CACHE` & `cluster_ep` org scoping, `_finalize_cluster_addons`).
  - `frontend/src/types/user.ts`: `OrgSummary`, `OrganizationSummary`, `OrgBaseRole`, `CreateOrgPayload`, `OrgExportResult`, `OrgImportResult`.
  - `frontend/src/utils/swrCache.ts` & `frontend/src/components/ClusterWorkspace/api.ts`: `getActiveSwrOrgId`, `setActiveSwrOrgId` (`tesserak_active_org_id`), `${userEmail}::${orgId}::${key}` cache isolation, and `currentSwrOrg()`.
  - `frontend/src/auth/AuthContext.tsx`: `useWorkspaceOrgs` (`orgsError` state cleared on success/logout), `X-Org-Id` interceptor injection across Auth0 and local-fallback sessions, `GET /api/orgs` reconciliation, and `sessionKey` workspace scoping.
  - `frontend/src/App.tsx` & `frontend/src/pages/Settings.tsx`: Top-bar Workspace Switcher (`data-testid="workspace-switcher"`), `+ Create Organization` dialog, `sessionKey || userEmail` route keying, and `Workspace & Backup` tab (`orgsError` + Retry `refreshOrgs` alert, `Export Workspace Bundle`, `Import Workspace`, and `ConfirmDeleteDialog`-guarded `Delete Workspace`).
- **Configuration & Usage**:
  - Export with `includeSecrets: true` enforces a passphrase of at least 8 characters and never exports `dek_enc` or `TESSERAK_SESSION_SECRET`; redacted exports replace credentials with `"[REDACTED]"` and set imported connectors/integrations to `needs_credentials`.
  - CLI import: `python -m org_portability import <bundle.json> [--passphrase ...] [--owner ...] [--name ...] [--slug ...]`.
- **Recent Updates**:
  - **2026-12-07**: Added `reconcile_legacy_sub_identity` (`backend/org_context.py`, invoked by `resolve_caller_email` and `cluster_access._connector_identity`) to automatically upgrade legacy `<provider>|...` `sub`-keyed personal workspaces in place or merge them into existing email personal workspaces with `enc:v2:` DEK re-encryption and shared-org/group/policy/user deduplication (`13` tests in `backend/test_multitenant_orgs.py`), and surfaced `orgsError` with a **Retry** button in `Settings.tsx` `Workspace & Backup` (`frontend/src/auth/AuthContext.tsx`, `frontend/src/pages/Settings.tsx`, `frontend/src/pages/Settings.test.tsx`).
  - **2026-12-06**: Implemented Phase 2 multi-tenant `org_id` schema & migration, `enc:v2:` per-org DEK encryption, `org_context.py` & `org_portability.py` API/CLI, tenant scoping & cache isolation across all backend services (including `integrations_service.py`, `_EKS_META_CACHE`/`cluster_ep`, `_sts_cache` secret-digest keying, `_connector_identity` JWT claim precedence, and `cluster_summary` org tracking; 10 tests in `backend/test_multitenant_orgs.py`), frontend Workspace Switcher, SWR org namespacing, `X-Org-Id` injection, and `Settings.tsx` Workspace & Backup UI (`frontend/src/App.test.tsx`).

---

## Team Invites, RBAC Policies & Dynamic Terminal Pod RBAC

- **Status**: Active
- **Purpose**: Provides multi-tenant team invites, 4 preset base roles (`owner`, `admin`, `operator`, `viewer`) plus `custom`, user groups, fine-grained allow/deny Kubernetes & platform policies (`explicit deny > allow > default deny`), route-level enforcement, dynamic least-privilege Terminal Pod RBAC synthesis & cleanup, and a 6-tab Users & Access Control interface inside `Settings.tsx`.
- **Entrypoints & Implementation**:
  - `backend/db.py`: 5 new ORM tables (`OrgInviteRecord`, `OrgGroupRecord`, `OrgGroupMemberRecord`, `OrgAccessPolicyRecord`, `OrgPolicyBindingRecord`).
  - `backend/rbac_policy.py`: Base role presets (`BASE_ROLE_PRESETS`), `EffectivePermissions`, `resolve_effective_permissions` (with deterministic `sha256` `policy_fingerprint`), `can_platform_permission` / `require_platform_permission`, `can_k8s_permission` / `require_k8s_permission`, resource-aware `is_namespace_restricted(effective, cluster_name, resource=..., action=...)`, case-insensitive lowercase `namespaces` normalization (`normalize_policy_rule`, `_namespace_matches`, `compile_k8s_rbac_rules` with deny subtraction and mixed wildcard + namespace-specific rule compilation), and FastAPI endpoints (`/api/orgs/invites/pending`, `/api/orgs/invites/accept`, `/api/orgs/{org_id}/members*`, `/invites*` with personal-workspace `HTTP 400` invite block and admin/group invite privilege-escalation guards, `/groups*`, `/policies*`, `/policy-bindings*`, `/access/me`, `/access/preview`) where explicit `deny` rules take precedence over `admin` base roles (`caller_mem.base_role != "owner"`).
  - `backend/org_context.py` & `backend/org_portability.py`: Atomic org deletion cleanup for invites/groups/policies/bindings, `policyFingerprint`/`platformScopes`/`isClusterAdmin` summary fields on `/api/orgs`, and workspace backup export/import of `groups`, `policies`, and `policyBindings` with ID remapping (`grp_id_map`, `pol_id_map`).
  - `backend/cluster_access.py`, `backend/cluster_explorer.py`, `backend/tesserak_router.py`, `backend/main.py`: Attaches `effective_permissions` to `ConnectorClusterAccess` (failing closed with HTTP `503` when `org_id` is set and RBAC lookup fails), enforces fail-closed `base_role == "none"` cluster filtering in `list_clusters` and `fleet_summary` using full-list & wildcard-probe `_has_cluster_k8s_view` / `_has_any_ns_view`, folds `policy_fingerprint` into `_caller_scope`, and enforces platform & resource-aware K8s RBAC across REST routes (`/summary`, `/resources/...`, `/events`), node detail/cordon (`filter_allowed_resources` pod filtering), WebSocket exec (`1008` close on deny), and multi-doc YAML apply (rejecting cluster-scoped resources under namespace-restricted policies even with forged `metadata.namespace`).
  - `backend/toolbox_connector.py`: Enforces `pods` `exec` & `isClusterAdmin`, invalidates/cleans up stale terminal sessions when `policy_fingerprint` changes, synthesizes least-privilege `Role`/`RoleBinding` or scoped `ClusterRole`/`ClusterRoleBinding` (or `cluster-admin` for `owner`/`admin` requesting `admin` mode), persists `rbac_resources_json` and `policy_fingerprint` on `ConnectorSessionRecord`, and cleans up generated RBAC on failure, session end, or 300s idle expiry (`test_rbac_policies.py`, `17` tests).
  - `frontend/src/types/user.ts`: `PolicyRule`, `EffectivePermissionsSummary`, `OrgMember`, `OrgInvite`, `PendingInvite`, `OrgGroup`, `OrgAccessPolicy`, `OrgPolicyBinding`.
  - `frontend/src/auth/AuthContext.tsx`: `useEffectiveAccess` fetches `GET /api/orgs/{activeOrgId}/access/me` on authenticated workspace changes and exposes `effectivePermissions`, `canPlatform(scope)`, and `refreshAccess()`, degrading gracefully on `{}` test mocks.
  - `frontend/src/pages/Settings.tsx`: 6 MUI v5 tabs (`General & Auth0`, `Members & Invites`, `Groups`, `Custom Policies`, `Effective Access Preview`, `Workspace & Backup`), including personal-workspace single-owner privacy enforcement (disabled invite form, disabled member role/removal controls, and inline **Create Organization Workspace** dialog via `createOrg`), incoming invite acceptance (`GET /api/orgs/invites/pending`, `POST /api/orgs/invites/accept`), visual allow/deny rule builder with presets, user/group policy bindings, effective access preview (`GET /api/orgs/{org_id}/access/preview`), and `<ConfirmDeleteDialog />` confirmations on all destructive actions (`frontend/src/pages/Settings.test.tsx`).
- **Recent Updates**:
  - **2026-12-07**: Enforced private single-owner personal workspaces by rejecting `POST /api/orgs/{org_id}/invites` with `HTTP 400` when `org.account_type == "personal"` (`backend/rbac_policy.py`, `backend/test_rbac_policies.py`: `18` tests) and disabling invites + member role/removal controls in `Settings.tsx` `Members & Invites` alongside an inline **Create Organization Workspace** dialog (`frontend/src/pages/Settings.test.tsx`).
  - **2026-12-06**: Fixed mixed wildcard + named namespace (`["*", "<ns>"]`) rule filtering in `compile_k8s_rbac_rules` (`backend/rbac_policy.py`, `_has_wildcard_namespace`) so cluster-scoped `clusterRules` consistently honor both mixed deny subtractions and mixed allow grants, with regression test coverage in `backend/test_rbac_policies.py` (`17` tests; `106` total backend tests).
  - **2026-12-06**: Hardened RBAC evaluation and enforcement with fail-closed `base_role == "none"` cluster filtering (`list_clusters`, `fleet_summary`), resource-aware `is_namespace_restricted` across `/summary`, `/resources/...`, and `/events`, wildcard-probe & full-list `_has_cluster_k8s_view` / `_has_any_ns_view`, lowercase `namespaces` normalization, and explicit-deny precedence for `admin` callers on RBAC management routes (`backend/test_rbac_policies.py`: `16` tests; `105` total backend tests).
  - **2026-12-06**: Delivered Phase 3 backend (`db.py`, `rbac_policy.py`, `org_context.py`, `org_portability.py`, `cluster_access.py`, `cluster_explorer.py`, `tesserak_router.py`, `main.py`, `toolbox_connector.py`, `test_rbac_policies.py`) and frontend (`types/user.ts`, `AuthContext.tsx`, 6-tab `Settings.tsx`, `Settings.test.tsx`).
