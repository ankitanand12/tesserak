# Tesserak Project Context

This document captures the current architecture, design decisions, database schema, API contracts, and UI patterns for **Tesserak** (`/Users/ankit/TW/tesserak`).

---

## 1. Tech Stack Summary

| Layer | Technologies | Notes |
| :--- | :--- | :--- |
| **Backend API** | FastAPI `0.128.8`, Uvicorn `0.39.0`, Pydantic `>=2.7,<3`, `httpx`, `websockets`, `PyYAML`, optional `redis.asyncio` | Serves HTTP, SSE, & WebSockets on `http://localhost:8000` (`backend/main.py`, `tesserak_router.py`, `cluster_explorer.py`, `toolbox.py`, `cache_backend.py`) |
| **AWS & Infra SDKs** | Boto3 `1.29.0`, CLI (`git`, `docker`, `aws`, `kubectl`) | Used for EKS, EC2, SSM, S3, SQS, STS, kubeconfig updates, and pod rollout verification |
| **Database** | PostgreSQL + SQLAlchemy `>=2.0,<2.1` + `psycopg2-binary>=2.9.9` | Configured via `DATABASE_URL` (default: `postgresql://tesserak:tesserak123@localhost:5432/tesserak`) |
| **Secret Encryption** | `cryptography>=41.0.0` (Fernet) | Encrypts AWS IAM secrets and integration tokens at rest in PostgreSQL |
| **Auth** | `@auth0/auth0-react` (`^2.30.0`), `auth0-fastapi-api` + local workspace fallback | Handled in `backend/auth.py` and `frontend/src/auth/AuthContext.tsx` |
| **Frontend UI** | React `^19.2.0`, TypeScript `^4.9.5`, React Router `^7.14.1` (`BrowserRouter`) | SPA on `http://localhost:3000`; `#` hash URLs removed in favor of clean paths |
| **UI Library** | Material UI `^5.16.14`, `@mui/lab` `^5.0.0-alpha.173`, Emotion `^11.14.0`, Recharts `^3.8.1` | Pinned to MUI v5; install frontend packages with `--legacy-peer-deps` |

---

## 2. Database Models (`backend/db.py`)

`DatabaseManager` manages SQLAlchemy ORM models in PostgreSQL:

| Model / Table | Purpose |
| :--- | :--- |
| `SettingRecord` | Platform key/value settings & encryption salt/key metadata |
| `AwsCatalogCacheRecord` (`aws_catalog_cache`) | Persists JSON payloads keyed by `cache_key` (e.g., `ec2_instance_types:<region>`) with `updated_at` |
| `MetadataCacheRecord` (`metadata_cache`) | Persists connector-mode EKS fleet discovery, API `/kinds`, `/summary`, and `/terminal/options` metadata JSON caches across reloads |
| `UserRecord` | Verified user accounts & roles |
| `EmailVerificationRecord` (`email_verifications`) | Pending 6-digit email OTP verification challenges and hashed signup payloads |
| `AwsConnectionRecord` | Multi-account AWS IAM connectors per user with encrypted credentials & STS account validation |
| `ClusterStateRecord` | Tracked EKS cluster state snapshots, creator/account metadata, and soft-delete timestamps |
| `IntegrationRecord` | Connected third-party developer tools / SCM / registry integrations |
| `GuardrailRuleRecord` | Policy rules enforced across clusters, resources, and manifests |
| `ApprovalRecord` | Pending/resolved guardrail approval requests |
| `PendingResourceRecord` | Provisioned or tracked AWS cloud resources & drift metadata |
| `PipelineRecord` | GitOps pipeline definitions, target cluster references, and run logs |
| `ConnectorSessionRecord` (`connector_terminal_sessions`) | Connector-mode cluster terminal pod/RBAC sessions and 300-second idle expiry tracking |
| `Record` (`toolbox_sessions_v1`) | Strict enterprise enrollment toolbox session metadata (when enrollment files are configured) |

---

## 3. Core Backend Behaviors & Decisions

### Strict Multi-Account Connector Scoping, Caching & Boto3 Pooling (`backend/connections.py`, `backend/main.py`)
- `ConnectionManager.get_connection_for_account(user_email, account_id)` validates a user's STS-validated connector matching `account_id`, backed by an in-process LRU `_ACCOUNT_CONN_CACHE` (`30s` TTL, max `1024` entries, invalidated across `ConnectionManager` instances on credential create/update/delete, and never written to external caches).
- `get_boto_client(...)` (`connections.py`) and `_pooled_boto_client(...)` (`main.py`) maintain thread-local `threading.local()` boto3 client pools (max `16` per thread, keyed by credential digest, region, service, and `_POOL_EPOCH`), automatically detecting `boto3.client` reference changes (`_LAST_BOTO3_CLIENT` under `_POOL_LOCK`) and rotating `_POOL_EPOCH` on credential invalidation or monkeypatching.
- Account-scoped endpoints (`get_aws_regions`, `get_aws_vpcs`, `get_aws_availability_zones`, `get_aws_vpc_subnets`, `create_vpc`, `create_cluster`, `_list_clusters_sync`, `_get_cluster_details_sync`, `create_cluster_nodegroup`, `scale_cluster_nodegroup`, `delete_cluster_nodegroup`, `delete_cluster`, `sync_cluster_state`) use `_resolve_account_connection(user_email, account_id)` so multi-account requests do not silently fall back to the first connector when a specific `account_id` is supplied.

### Hybrid Catalog Caching & Optional Platform Read-Only Fallback
- EC2 instance type metadata per region is stored in an in-memory map backed by `AwsCatalogCacheRecord` (`aws_catalog_cache`).
- `_get_cached_ec2_catalog_only(region)` reads from memory or PostgreSQL **without requiring AWS credentials** when `refresh=False` and data is already cached (`$0` AWS cost, instant UI load).
- When a cache miss occurs or `refresh=True`, `get_catalog_connection(user_email, account_id)` resolves:
  1. Platform read-only fallback (`TESSERAK_CATALOG_AWS_ACCESS_KEY_ID`, `TESSERAK_CATALOG_AWS_SECRET_ACCESS_KEY`, `TESSERAK_CATALOG_AWS_REGION`) when configured, or
  2. The user's `account_id` connector (or first active user connector if `account_id` is omitted or `'catalog'`).
- Read-only AWS catalog APIs (`eks:DescribeAddonVersions`, `ec2:DescribeInstanceTypes`, standard `ssm:GetParameter`) reject unsigned HTTP calls, so credentials (either platform catalog IAM or user connector) are used when refreshing live data.

### EKS Cluster Soft-Delete, State Reconciliation & Kubernetes Inspection
- `delete_cluster` records `deleteInitiatedBy="tesserak"` and soft-deletion timestamps; `_list_clusters_sync` retains deleted clusters for `DELETED_CLUSTER_RETENTION_DAYS = 7` (UTC-safe calculation) before removing stale audit entries.
- `_list_clusters_sync` and `sync_cluster_state` (`POST /clusters/{cluster_name}/sync`) reconcile live AWS `nodeGroups`, `status`, `version`, and `endpoint` with local PostgreSQL state via `StateData.record_state_change` and return exact `stateDifferences`.
- `install_community_addon` / `_install_community_addon_sync` and `POST /clusters/{cluster_name}/community-addons` install selected community Kubernetes add-ons via isolated Helm CLI execution, and `_get_cluster_details_sync` merges live `helm list -A -o json` releases into `communityAddons`.
- `_get_cluster_details_sync` merges EC2 instance metadata with live cluster state via `kubectl get nodes,pods -A -o json`, exposing per-node and pod status/IP/creation timestamps to `ClusterDetails`.

### Cloud Resources & CI/CD Pipelines
- `resources_service.py`: Uses paginated S3/SQS listing ordered newest-first so newly created buckets/queues appear immediately in `/resources`.
- `pipelines_service.py`: Runs Stage 5 pod verification using `kubectl rollout status` so completed pipelines report running container state cleanly; `DELETE /api/pipelines/{id}` defaults `cleanup_cluster=true` to clean up cluster workloads created by the pipeline.

### Kubernetes Fleet, Resource Browser & Cluster Terminal
- `cache_backend.py` provides `CacheBackend` (`InMemoryCacheBackend` bounded LRU with `_MISSING` sentinel and `singleflight`, plus optional `RedisCacheBackend` activated via `REDIS_URL` using `SCAN` + `UNLINK` prefix deletion, fail-closed `GETDEL`/Lua `pop_once`, and in-memory fallback for reads/writes).
- `cluster_access.py` supports both **AWS IAM Connector Mode** (default, using the user's connected `ConnectionManager` account + EKS CA verification + presigned STS bearer token + pooled keep-alive `httpx.AsyncClient` + `stream_log` for live pod logs + DB/memory fleet discovery cache) and strict **Enterprise Enrollment Mode** (when `TESSERAK_CLUSTER_ACCESS_FILE` is set).
- `auth.py` caches Auth0 OIDC discovery/JWKS responses (`_LongLivedAuth0Cache` + shared `httpx.AsyncClient` `_auth0_custom_fetch`) and verified Auth0 RS256 tokens (`_VERIFIED_JWT_CACHE`) bounded by token `exp`.
- `cluster_explorer.py` serves:
  - Consolidated `GET /api/kubernetes/fleet-summary` (`fleet_summary`, `asyncio.Semaphore(6)` per-cluster fanout with isolated `summaryError` reporting) and `ClusterOverviewRefresher` (`startup_overview_refresher` / `shutdown_overview_refresher` in `main.py`, `60s` cadence for active connector users, skipped in enrolled mode or when `TESSERAK_DISABLE_BG_REFRESH=1`).
  - Caller/IAM-scoped connector caches (`_caller_scope`) for preferred-version discovery (`/kinds`, `ce:gvr:` 300s singleflight), paginated inventory (`/resources/...` with `500`-item limit, `10s` `ce:list:` cache, server-side `q` filter `_filter_rows_by_q`, and Secret masking), `/summary` (`500`-item page folding + background SWR), `/nodes/{name}/detail` (`ce:node:` 45s), `120s` negative Metrics Server cache (`ce:metrics404:`), and `_invalidate_cluster_caches` after mutations (`/nodes/{name}/cordon`, `/resources/apply`, resource deletion, `/ephemeral-containers`). Enrolled mode never uses connector discovery/list caches. `?refresh=true` bypasses caches.
  - Live SSE log streaming via `GET /api/kubernetes/{account_id}/{region}/{cluster_name}/logs/stream` (`pod_logs_stream`, emitting `event: log`, `15s` `: keepalive`, `event: error`, `event: end`, capped at `1800s` / `16 MiB`) alongside bounded `GET .../logs`.
  - Ephemeral debug container injection (`POST /api/kubernetes/{account_id}/{region}/{cluster_name}/pods/{namespace}/{pod}/ephemeral-containers`, `create_ephemeral_container` with `IMAGE_REF_RE` validation and strategic-merge-patch) and single-use Pod Exec tickets (`POST .../exec-ticket` + `WS .../exec` via `get_cache().pop_once(...)`).
- `toolbox.py`, `toolbox_connector.py`, `toolbox/pod_manifest.yaml`, and `k8s_ws.py` render isolated terminal pods parameterized by preset or validated public Docker images, attach `bash`/`sh` PTY WebSockets (`v4.channel.k8s.io`, `ping_interval=20`, `ping_timeout=20`, `SHELL_EXITED` clean exit frames, and `on_disconnect` activity flush), support changing `node`, `namespace`, `image`, `accessLevel`, `debugMode`, and `shell` on the go, debounce DB activity writes (`_ACTIVITY_DB_DEBOUNCE_SECONDS = 10.0`, `_SESSION_SNAP_CACHE` `5s`), clean up ephemeral Pod + ServiceAccount + ClusterRoleBinding objects in parallel, wait up to `START_TIMEOUT_SECONDS = 900` while `starting`, and expire idle sessions `300` seconds after becoming `ready`. Strict enrollment toolbox (`toolbox_store.py` / `toolbox_worker.py`) stays active whenever `TESSERAK_TOOLBOX_ENROLLMENT_FILE` is configured.
- `frontend/src/components/ClusterWorkspace/` (`Capacity.tsx`, `ResourceExplorer.tsx`, `ClusterToolbox.tsx`, `TerminalDockContext.tsx`, `GlobalTerminalDrawer.tsx`, `TerminalSurface.tsx`, `api.ts`) and `frontend/src/pages/ClusterWorkspace.tsx` implement consolidated Fleet loading (`/api/kubernetes/fleet-summary` with `localStorage` SWR hydration and `404`/`405` legacy fallback), `useClusterRead` stale-data retention across same-URL `revision` revalidations, SSE `PodLogs` with pause/resume and `404`/`405` fallback, `PodTerminalTab` ephemeral debug container launcher (`Launch Ephemeral Container`) and `SHELL_EXITED` handling, Node/Pod inspectors, `+ Create Resource` YAML dialog, leaf `IdleCountdownChip` rendering, and a fixed VS Code-style minimizable/closeable bottom terminal drawer across all Tesserak routes.

### Environment Variables & Test / Benchmark Commands
- **Key Workspace Env Vars**: `DATABASE_URL`, `REDIS_URL` (optional Redis cache backend), `TESSERAK_DISABLE_BG_REFRESH` (`1` disables `ClusterOverviewRefresher`), `TESSERAK_CLUSTER_ACCESS_FILE` / `TESSERAK_CLUSTER_BROKER_TOKEN_FILE` / `TESSERAK_TOOLBOX_ENROLLMENT_FILE` (strict enterprise enrollment mode), `TESSERAK_TERMINAL_CUSTOM_IMAGE`, `TESSERAK_CATALOG_AWS_*`, `AUTH0_DOMAIN` / `AUTH0_AUDIENCE`.
- **Backend Tests**: `.venv/bin/python -m unittest discover -s backend -p "test_*.py"` (including `backend/test_cache_and_perf.py`).
- **Workspace ASGI Benchmark**: `.venv/bin/python backend/benchmark_workspace.py --mode after` (deterministic latency & upstream API call counts across Fleet load, Resource Browser clicks, Pod Logs polling vs SSE TTFT, and Metrics 404 negative cache).
- **Frontend Tests**: `cd frontend && CI=true npm test -- --watchAll=false` (including `src/components/ClusterWorkspace/Workspace.test.tsx`).

---

## 4. Frontend Architecture & Key Components

### Routing & Layout Shell (`frontend/src/App.tsx`)
- Uses `BrowserRouter` (`ROUTE_TITLES` sets per-route `document.title`) wrapping `TesserakAuthProvider` and `AppShell`.
- Unauthenticated visitors have dedicated routes `/login` (`Sign In`) and `/register` (`Create Account`, alias `/signup`); visiting `/` or any protected route while signed out redirects cleanly to `/login` (preserving deep links in `sessionStorage` under `tesserakReturnTo`).
- Primary palette (`obsidianBlueTheme`): Obsidian Black (`#09090b`), Crisp White / Slate (`#ffffff` / `#f8fafc`), Electric Blue (`#2563eb`).
- Sidebar drawer (`drawerWidth = 248`, collapsed `miniDrawerWidth = 68`) persists its open/collapsed state in `localStorage` (`tesserak_sidebar_open`) across hard refreshes and collapses into a persistent clickable icon rail with tooltips and links to:
  - `/overview` (`Dashboard`, aliases `/` & `/dashboard` redirect to `/overview`)
  - `/clusters` (`Clusters`), `/clusters/:clusterName` (`ClusterDetails`), `/create-cluster` (`CreateCluster`), and `/clusters/workspaces/fleet` (`KubernetesFleet`)
  - `/clusters/:accountId/:region/:clusterName/{overview,browse,terminal}` (`ClusterWorkspace`, linked via sidebar `Resource Browser` and inline row actions).
  - `/resources` (`CloudResources`, alias `/infrastructure`)
  - `/pipelines` (`Pipelines`)
  - `/guardrails` (`Guardrails`, alias `/security`)
  - `/integrations` (`Integrations`, alias `/connectors`)
  - `/settings` (`Settings`) & `/profile` (`Profile`)

### Launch Wizard & Ergonomics (`frontend/src/components/CreateCluster/`)
- `ClusterBasicDetails.tsx`: AWS account, region, K8s version (`1.28`-`1.35` dynamic discovery), `bootstrapClusterCreatorAdminPermissions`, `authenticationMode`.
- `ClusterEnvironment.tsx`: Expanded setup modal (`Dialog` `maxWidth="lg"`, `92vw`, max `1080px`), VPC & subnet selectors (`filterSelectedOptions` hides already-picked subnets), IPv4/IPv6 + Service IPv4 CIDR, Prod-gated `deletionProtection`, and Initial Managed Node Group controls.
- `InstanceTypeSelect.tsx`: MUI `Autocomplete` with `freeSolo`; separates local `inputText` state (`isEditingRef`) from `selectedOption` so typing/clearing completely works without snap-back, ranks prefix matches ahead of substring matches, and shows vCPU / Memory GiB / architecture / GPU chips. Falls back to static common types if AWS/cache is offline.
- `NumericCountField.tsx`: Decoupled string buffer during focus so users can clear or type multi-digit node counts freely before clamping on blur/commit.
- `ClusterAddons.tsx` & `ClusterPreview.tsx`: Dynamic add-on version matrix and launch preview.

### Shared Safety & Utilities
- `ConfirmDeleteDialog.tsx`: Shared destructive confirmation dialog used across deletions (clusters, node groups, pods, Helm add-ons, pipelines, resources, integrations, connectors).
- `Clusters/AddOnDetailsDialog.tsx`: Clickable AWS EKS & Community/Helm add-on inspector modal (`Overview & Access` domain/Ingress/Service endpoints & notes, `Install Logs & Events`, `Custom Values (values.yaml)` editor with recommended presets, and confirmation-guarded Helm uninstall via `GET/DELETE /clusters/{cluster_name}/community-addons/{addon_id}`).
- `Clusters/NodeDetailsDialog.tsx`: Node detail inspector with paginated pod list (`10` pods per page) and clickable pod rows.
- `Clusters/NodeGroupDetailsDialog.tsx`: AWS EKS node group inspector modal (configuration summary banner + 8 tabs covering Details, Nodes, Health issues, Labels, Update config, Taints, Update history, and Tags) plus Public/Private subnet labeling.
- `Clusters/PodDetailsDialog.tsx`: Kubernetes pod inspector (Structured/Raw view, expandable Containers/Init Containers, Conditions, auto-refreshing `5s` live Events via `GET /clusters/{cluster_name}/pods/{namespace}/{pod_name}/events`, Volumes, Labels, and confirmation-guarded Restart/Delete Pod actions via `POST/DELETE /clusters/{cluster_name}/pods/{namespace}/{pod_name}`).
- `auth/AuthContext.tsx`: Preserves Auth0/Google/GitHub SSO `picture` URLs across PostgreSQL profile hydration (`tesserak-profile-updated` event sync + DB backfill), normalizes GitHub OAuth `nickname`/private-email identities (`resolveAuth0Identity`), and manages signed `email` session tokens alongside `Auth0SdkBridge`.
- `components/Auth/AuthPage.tsx`: Supports Auth0 SSO (Universal Login, Google SSO `google-oauth2`, GitHub SSO `github`, and Enterprise SAML) plus 6-digit OTP-verified Individual and Organization email registration (`verify_email_registration_otp`), tab-switch form reset, and post-auth `Snackbar` feedback.
- `config/api.ts`: Centralized backend URL & auth-interceptor matching (`getApiBaseUrl`, `apiUrl`, `isBackendApiRequest`) supporting `REACT_APP_API_URL`, runtime `window.__TESSERAK_CONFIG__.API_URL`, automatic same-origin proxy routing (`frontend/package.json` `"proxy"`) on forwarded tunnels/remote hosts, and localhost fallback, paired with `get_cors_settings()` in `backend/main.py`.
- `utils/`: `swrCache.ts` (memory + `localStorage`-backed stale-while-revalidate client caching with quota-safe eviction), `dateUtils.ts`, `imageUtils.ts`, `regionMapping.ts`.
- `types/`: `cluster.ts`, `platform.ts`, `user.ts`.

---

## 5. File Inventory

### Backend (`backend/`)
`__init__.py`, `auth.py`, `benchmark_workspace.py`, `cache_backend.py`, `cluster_access.py`, `cluster_explorer.py`, `connections.py`, `db.py`, `integrations_service.py`, `k8s_ws.py`, `main.py`, `migrate_json_to_pg.py`, `pipelines_service.py`, `requirements.txt`, `resources_service.py`, `state_management.py`, `state_manager.py`, `tesserak_router.py`, `toolbox.py`, `toolbox_broker.py`, `toolbox_connector.py`, `toolbox_kube.py`, `toolbox_policy.py`, `toolbox_store.py`, `toolbox_worker.py`, `toolbox/pod_manifest.yaml`, `test_cache_and_perf.py`, `test_cluster_access.py`, `test_cluster_explorer.py`, `test_connector_workspace.py`, `test_fixes.py`, `test_toolbox.py`, `.env.example`.

### Frontend ClusterWorkspace (`frontend/src/components/ClusterWorkspace/`)
`api.ts`, `Capacity.tsx`, `ClusterToolbox.tsx`, `ClusterToolbox.test.tsx`, `GlobalTerminalDrawer.tsx`, `ResourceExplorer.tsx`, `TerminalDockContext.tsx`, `TerminalSurface.tsx`, `Workspace.test.tsx`.

### Frontend Tests (`frontend/src/`)
`App.test.tsx`, `config/api.test.ts`, `components/ClusterWorkspace/ClusterToolbox.test.tsx`, `components/ClusterWorkspace/Workspace.test.tsx`, `components/Connectors/ConnectorForm.test.tsx`, `components/CreateCluster/CreateClusterWizard.test.tsx`, `pages/ClusterDetails.test.tsx`, `pages/OverviewAndClusters.test.tsx`, `pages/PipelinesAndCloudResources.test.tsx`.
