# Tesserak | EKS & Cloud Internal Developer Platform

Tesserak is a full-stack Kubernetes and AWS cloud internal developer platform (IDP) for provisioning Amazon EKS clusters, discovering and remediating cloud resources, enforcing policy guardrails, and running GitOps CI/CD pipelines from a unified interface.

---

## Key Capabilities

### 1. Amazon EKS Cluster Lifecycle & State Reconciliation
- **Multi-Step Launch Wizard (`/create-cluster`)**:
  - **Basic Details (`ClusterBasicDetails`)**: Cluster name, AWS account selector, region discovery, Kubernetes version selector, and EKS Cluster Access controls (`bootstrapClusterCreatorAdminPermissions`, `authenticationMode`).
  - **Environment & Networking (`ClusterEnvironment`)**: VPC discovery and inline VPC creation (`POST /api/vpc`), public/private subnet selection (`filterSelectedOptions` prevents duplicate picks), IPv4/IPv6 and custom Service IPv4 CIDR configuration, Production-conditional Deletion Protection (`deletionProtection`), and Initial Managed Node Group setup.
  - **EC2 Instance Type Selector (`InstanceTypeSelect`) & Node Sizing (`NumericCountField`)**: Searchable AMI-compatible EC2 instance selector displaying vCPU count, memory (GiB), architecture, and GPU badges; full input clearing and prefix-prioritized filtering; free-typing numeric count fields for min/desired/max node counts.
  - **Add-ons & Preview (`ClusterAddons`, `ClusterPreview`)**: Add-on version discovery per Kubernetes version and stacked configuration summary before launch.
- **Background Reconciliation & Audit Retention (`/clusters`)**:
  - Polls live AWS EKS cluster state every 60 seconds, detects state drift (`Synced`, `Needs Sync`, `Missing / Deleted`), and triggers one-click state synchronization (`POST /clusters/{cluster_name}/sync`).
  - Retains deleted clusters for **7 days** (`DELETED_CLUSTER_RETENTION_DAYS = 7`) for audit history before pruning.
- **Cluster Deep Inspection (`/clusters/:clusterName`, `NodeDetailsDialog`, `NodeGroupDetailsDialog`, `PodDetailsDialog`, `AddOnDetailsDialog`)**:
  - Inspects VPC/networking, access mode, nodegroups (create, scale, edit labels/taints/tags/update-config/auto-repair, delete, clickable 8-tab inspector), merged EC2 + Kubernetes nodes (`NodeDetailsDialog`), live running pods with auto-refreshing `5s` Kubernetes events and Restart/Delete actions (`PodDetailsDialog`), and AWS EKS / Helm community add-ons (`AddOnDetailsDialog` with execution logs, domain/access guides, custom `values.yaml` overrides, and Helm uninstall).
- **EKS Version Support Window & In-App Upgrade / Rollback (`SupportChip`, `ClusterUpgradeDialog`, `backend/eks_support.py`)**:
  - Classifies each cluster against AWS's Kubernetes support catalog (`standard`, `standard_ending`, `extended`, `ending`, `expired`, `unknown`) across `/clusters`, Fleet Overview, and Cluster Details, with extended-support billing disclosures.
  - Drives one-minor-hop upgrades in order (control plane → node groups → EKS add-ons with `resolveConflicts=PRESERVE` carrying forward existing `configurationValues`) and 7-day-window control-plane/node-group/add-on rollbacks with `cluster_mutation_logs` attribution and live 5-second progress/rollback-plan polling.

### 2. Multi-Account Connector Scoping & Hybrid AWS Catalog Caching
- **Strict Account Scoping (`backend/connections.py`)**: Account-scoped AWS endpoints (`/api/aws/regions/{account_id}`, `/vpcs`, `/zones`, `/subnets`, `POST /api/vpc`, and `/clusters*`) resolve the authenticated user's specific AWS connector matching `account_id`.
- **Hybrid Memory + PostgreSQL Catalog Cache (`backend/db.py` `aws_catalog_cache`)**:
  - EC2 instance types per region are cached in memory and persisted in PostgreSQL (`AwsCatalogCacheRecord`) so subsequent opens load immediately without re-querying AWS.
  - Optional platform read-only catalog credentials (`TESSERAK_CATALOG_AWS_ACCESS_KEY_ID`, `TESSERAK_CATALOG_AWS_SECRET_ACCESS_KEY`, `TESSERAK_CATALOG_AWS_REGION`) can power catalog APIs (`/api/aws/eks-versions`, `/addon-versions`, `/eks-ami`, `/eks-instance-types`) alongside user connectors.

### 3. Cloud Resources Discovery & Drift Remediation (`/resources`)
- Discovers live AWS S3 buckets (paginated), SQS queues, ElastiCache Redis, and RDS instances.
- Supports blueprint provisioning, encryption/public-access drift checks, and remediation actions.

### 4. GitOps CI/CD Pipelines (`/pipelines`)
- Executes real `git ls-remote` verification, `git clone`, optional Docker build, Guardrail manifest scan, `kubectl apply`, and `kubectl rollout status` pod readiness checks.
- Provides collapsible stdout/stderr trace logs and cleans up deployed Kubernetes resources when deleting a pipeline (`?cleanup_cluster=true` default).

### 5. Guardrails, Integrations & Safety Confirmations
- **Guardrails (`/guardrails`)**: Policy rule management and resource approval workflows (`tesserak_router.py`).
- **Integrations (`/integrations`)**: Multi-method AWS connectors (`OIDC Keyless` RS256 web-identity federation — recommended and selected by default for new connections, `IAM Role` cross-account `sts:AssumeRole` with CloudFormation stack onboarding via `tesserak-aws-role.yml`, direct `Access Keys`, and opt-in `Host / EC2 Instance Profile`) plus third-party tool connections stored in PostgreSQL (`AwsConnectionRecord`, `IntegrationRecord`) with per-org DEK Fernet encryption and `ConnectionPublic` secret redaction.
- **Safe Destructive Actions (`ConfirmDeleteDialog`)**: Consistent confirmation dialog across cluster, nodegroup, pipeline, resource, connector, and integration deletions.
- **Authentication & Clean URLs**: Auth0 SSO integration (`@auth0/auth0-react` / `auth0-fastapi-api`) plus individual/organization email workspace sign-in, routed cleanly with React Router `BrowserRouter`.

### Kubernetes fleet, resource browser and cluster terminal

Open **Resource Browser** in the left navigation bar (`/clusters/workspaces/fleet`) or use **Browse** / **Terminal** directly from any active cluster row in **Clusters (EKS)** or inside Cluster Details.

- **AWS IAM Connector Mode (Default):** Works out-of-the-box with your connected AWS accounts (`Integrations`) using STS-signed EKS authentication and CA-verified HTTPS/WSS transport.
  - **Clusters Created Outside Tesserak**: If a cluster was created with the Console, CLI or Terraform, its Kubernetes API rejects the workspace connector role with `401 Unauthorized` until it trusts that role. Tesserak shows a **Cluster access required** banner in the workspace and, for the workspace owner, a **Grant Cluster Access** action that creates an EKS access entry for the connector role (only owners see it, because the entry applies to every workspace member). The policy selector defaults to **Read-Only (`AmazonEKSViewPolicy`)**; choose **Cluster Admin (`AmazonEKSClusterAdminPolicy`)** only when you need the Cluster Terminal (it creates a ServiceAccount and ClusterRole/ClusterRoleBinding and execs pods). Every grant and revoke (behind a confirmation dialog) is written to `cluster_access_audit_logs`. Clusters in `CONFIG_MAP` authentication mode cannot use access entries — the banner prints the exact `eksctl create iamidentitymapping` and `kube-system/aws-auth` snippet to run instead. Note that access is workspace-wide: connectors are shared per workspace, so all members use the same cluster identity and are scoped by their Tesserak base role, groups and policies (denials there return `403`, not `401`).
  - **Fleet & Cluster Overview**: Live CPU/Memory capacity, allocatable/requests/limits/usage breakdown, node error status, schedulable vs. unschedulable node donut charts, cluster counts by region/version, and per-node resource utilization tables.
  - **Resource Browser**: Discover built-in Kubernetes kinds and CRDs (`Nodes`, `Events`, `Namespaces`, `Workloads`, `Config & Storage`, `Networking`, `RBAC`, `Custom Resource`), filter Events by Warning/Normal, inspect Node details (`Summary`, `YAML` with `Hide Managed Fields`, `Conditions`, Pods on Node, `Cordon`/`Uncordon`), inspect Pod logs & container shell (`Terminal` tab), and apply YAML manifests via **Create Resource**.
  - **Cluster Terminal & Persistent Bottom Dock**: Renders an isolated pod from [`backend/toolbox/pod_manifest.yaml`](backend/toolbox/pod_manifest.yaml) with 5 built-in presets (`Ubuntu/Alpine/CentOS Kubernetes utilities`, `Alpine Netshoot`, `K9s`), custom public image entry, optional `TESSERAK_TERMINAL_CUSTOM_IMAGE` env preset, **on-the-go switching** for Node/Namespace/Image/`bash|sh`/Pod RBAC/Debug Mode while starting or running, a fixed VS Code-style minimizable/closeable bottom drawer accessible from any Tesserak page, up to 15 minutes for image pulls/node scaling while starting, and automatic pod + RBAC cleanup after **5 minutes (`300s`)** of inactivity once ready (clicking Terminal again launches a fresh pod).
- **Enterprise Enrollment Mode (Optional):** When `TESSERAK_CLUSTER_ACCESS_FILE` and `TESSERAK_TOOLBOX_ENROLLMENT_FILE` are set, access enforces signed per-operator IAM bindings, read-only metadata projection, digest-pinned toolbox images, and external runtime auditor attestation (see [the enterprise toolbox guide](backend/toolbox/README.md)).

### 6. Multi-Tenant Workspaces, Per-Org DEK Encryption & Backup Portability
- **Workspaces & `X-Org-Id` Scoping (`backend/org_context.py`, `frontend/src/auth/AuthContext.tsx`, `frontend/src/App.tsx`)**: Every signup receives a `personal` or `organization` workspace (`organizations`, `org_memberships`), and operators can create or switch workspaces from the top-bar Workspace Switcher (`X-Org-Id` header + `${userEmail}::${orgId}::${key}` SWR cache isolation in `swrCache.ts`).
- **Per-Org Envelope Encryption (`backend/db.py`)**: Each workspace stores a dedicated Fernet Data Encryption Key (`OrganizationRecord.dek_enc`) wrapped by the platform master key (`TESSERAK_SESSION_SECRET`), protecting AWS connector and integration secrets with `enc:v2:` encryption (`enc:v1:` legacy fallback + automatic startup migration via `migrate_legacy_user_tenants()`).
- **Workspace Export/Import (`backend/org_portability.py`, `Settings -> Workspace & Backup`)**: Export (`POST /api/orgs/{org_id}/export`) and import (`POST /api/orgs/import`) `tesserak.org.bundle/v1` JSON bundles with optional passphrase-encrypted secrets (`PBKDF2-HMAC-SHA256`, `600,000` iterations) or redacted credentials, plus CLI import:

```bash
python -m org_portability import <bundle.json> [--passphrase ...] [--owner ...] [--name ...] [--slug ...]
```

Import treats the bundle's `crypto` header as untrusted: a bundle whose `crypto.iterations` is not exactly `600,000` is rejected with `422` rather than having its cost honoured, so a bundle cannot make the server run an attacker-chosen amount of PBKDF2 work. Absent or zero iterations fall back to `600,000`, and redacted exports (which carry `iterations: 0`) import normally.

### 7. Team Invites, 4 Base Roles, Custom Policies & Dynamic Terminal Pod RBAC
- **4 Base Roles + Custom (`backend/rbac_policy.py`)**: Organization memberships assign `owner`, `admin`, `operator`, `viewer`, or `custom` (zero-preset policy-only access), combined with reusable user groups (`org_groups`, `org_group_members`) and fine-grained allow/deny policies (`org_access_policies`, `org_policy_bindings`).
- **Explicit-Deny Policy Engine**: `resolve_effective_permissions` evaluates `explicit deny > allow > default deny` across platform scopes (`connectors:*`, `clusters:*`, `resources:*`, `guardrails:*`, `approvals:*`, `pipelines:*`, `integrations:*`, `org:*`, `members:*`, `groups:*`, `policies:*`) and Kubernetes rules (`clusters`, `namespaces`, `k8sResources`, `VALID_K8S_ACTIONS` = `view`/`logs`/`exec`/`create`/`edit`/`delete`/`admin`), computing a deterministic `sha256` `policy_fingerprint` included in explorer cache keys (`_caller_scope`).
- **Team Invites & 6-Tab Settings UI (`frontend/src/pages/Settings.tsx`)**: Manage organization access under `General & Auth0`, `Members & Invites` (outgoing invites + pending invite acceptance via `/api/orgs/invites/pending` and `/api/orgs/invites/accept`), `Groups`, `Custom Policies`, `Effective Access Preview`, and `Workspace & Backup`.
- **Dynamic Least-Privilege Terminal Pod RBAC (`backend/toolbox_connector.py`)**: Terminal pods enforce `pods/exec` and `isClusterAdmin` checks, dynamically synthesize namespaced `Role`/`RoleBinding` or scoped `ClusterRole`/`ClusterRoleBinding` objects via `compile_k8s_rbac_rules` (`cluster-admin` only for `owner`/`admin` in `admin` mode), track generated names in `rbac_resources_json`, and delete them automatically on failure, disconnect/end, or 300s idle timeout.

---

## Architecture & Repository Layout

```text
tesserak/
├── .dockerignore
├── .env.docker.example          # Docker Compose env template (local & public HTTPS)
├── Caddyfile                    # Caddy auto-HTTPS reverse proxy for public domain deployment
├── docker-compose.yml           # postgres, optional redis (--profile scale), backend, frontend
├── docker-compose.prod.yml      # Production Caddy HTTPS overlay (ports 80/443)
├── README.md
├── PROJECT_CONTEXT.md
├── GEMINI.md
├── CHANGELOG.md
├── docs/
│   ├── designs/                 # Architecture & feature design records
│   └── FEATURES.md              # Living feature catalog across backend & frontend
├── backend/
│   ├── Dockerfile               # Multi-arch python:3.12-slim + git/kubectl/helm/aws + non-root user
│   ├── main.py                  # FastAPI entry point, EKS/VPC/Catalog/Upgrade/Rollback APIs
│   ├── eks_support.py           # Pure EKS Kubernetes support-lifecycle classifier
│   ├── tesserak_router.py       # Overview, Resources, Guardrails, Approvals, Pipelines APIs
│   ├── db.py                    # SQLAlchemy models & PostgreSQL DatabaseManager
│   ├── connections.py           # Multi-method AWS connectors, STS resolution/caching & CFN metadata
│   ├── aws_oidc.py              # Built-in RS256 OIDC Identity Provider & JWKS discovery
│   ├── templates/
│   │   └── tesserak-aws-role.yml # Parameterized IAM-only CloudFormation onboarding stack
│   ├── auth.py                  # Auth0 / user session identity resolution
│   ├── org_context.py           # TenantContext, X-Org-Id resolution & /api/orgs CRUD
│   ├── org_portability.py       # tesserak.org.bundle/v1 workspace export/import API & CLI
│   ├── rbac_policy.py           # Base roles, invites, groups, custom policies & K8s RBAC compiler
│   ├── state_manager.py         # Local DB cluster state persistence
│   ├── state_management.py      # Live AWS EKS state inspection
│   ├── resources_service.py     # AWS S3/SQS/RDS/Redis discovery & drift checks
│   ├── pipelines_service.py     # Subprocess Git/Docker/kubectl CI/CD runner & cleanup
│   ├── integrations_service.py  # Platform integrations service
│   ├── migrate_json_to_pg.py    # Legacy JSON-to-PostgreSQL migration utility
│   ├── test_addon_irsa.py       # EKS add-on IRSA & OIDC provider tests
│   ├── test_auth_userinfo_parity.py # Auth0 env fallback, /userinfo & parity tests
│   ├── test_aws_auth_methods.py # Multi-method AWS auth, CFN, OIDC & gating tests
│   ├── test_cluster_access.py   # Cluster access entry, 401 diagnostics & owner-only gate tests
│   ├── test_cluster_upgrade.py  # In-app EKS upgrade, add-on PRESERVE & rollback tests
│   ├── test_connections_uniqueness.py # Global single-connector-per-AWS-account tests
│   ├── test_eks_support.py      # EKS version support classifier & parse_version tests
│   ├── test_fixes.py            # Backend unit & regression tests
│   ├── test_multitenant_orgs.py # Multi-tenant orgs, DEK & portability tests
│   ├── test_rbac_policies.py    # RBAC policy engine, route enforcement & Terminal Pod RBAC tests
│   ├── requirements.txt
│   └── .env.example
└── frontend/
    ├── Dockerfile               # Multi-stage node:20-alpine build -> nginx-unprivileged:1.27-alpine (:8080)
    ├── nginx.conf               # Reverse proxy (/.well-known/, /api/, /clusters SPA vs API, SSE/WS, /runtime-config.js)
    ├── docker-entrypoint.sh     # Runtime config generator for window.__TESSERAK_CONFIG__
    ├── package.json
    ├── tsconfig.json
    ├── public/
    │   ├── index.html
    │   └── runtime-config.js    # Default runtime config stub for local CRA dev
    └── src/
        ├── App.tsx              # obsidianBlueTheme, Layout shell, BrowserRouter routes
        ├── auth/AuthContext.tsx # Auth0 + local session provider
        ├── config/api.ts        # Runtime & build-time API / Auth0 config resolution
        ├── pages/               # Dashboard, Clusters, ClusterDetails, CreateCluster,
        │                        # CloudResources, Pipelines, Guardrails, Integrations,
        │                        # Settings, Profile (+ legacy route alias pages)
        ├── components/          # Reusable UI primitives & feature modules
        │   ├── Auth/            # AuthPage
        │   ├── Clusters/        # NodeDetailsDialog, NodeGroupDetailsDialog,
        │   │                    # PodDetailsDialog, AddOnDetailsDialog
        │   ├── Connectors/      # ConnectorForm, ConnectorList
        │   └── CreateCluster/   # ClusterBasicDetails, ClusterEnvironment, ClusterAddons,
        │                        # ClusterPreview, InstanceTypeSelect, NumericCountField
        ├── types/               # cluster.ts, platform.ts, user.ts
        └── utils/               # dateUtils.ts, imageUtils.ts, regionMapping.ts, swrCache.ts
```

---

## Prerequisites

- **Python**: 3.10+ (e.g., 3.12 virtualenv) recommended (3.9.2+ minimum required by the Auth0 API SDK)
- **Node.js & npm**: Node 18+ recommended
- **PostgreSQL**: Local or remote instance configured via `DATABASE_URL` (for Docker Compose, set `POSTGRES_PASSWORD` in `.env`)
- **CLI Tools (for CI/CD pipelines, pod inspection & community add-ons)**: `git`, `docker`, `aws`, `kubectl`, `helm`

---

## Docker Compose Quickstart (Local & EC2)

Run the full stack (`postgres`, `backend`, `frontend`) with one command:

```bash
[ -f .env ] || cp .env.docker.example .env
grep -q '^POSTGRES_PASSWORD=.\+' .env || printf '\nPOSTGRES_PASSWORD=%s\n' "$(openssl rand -hex 24)" >> .env
grep -q '^TESSERAK_SESSION_SECRET=.\+' .env || printf 'TESSERAK_SESSION_SECRET=%s\n' "$(openssl rand -hex 32)" >> .env
docker compose up -d --build
```

- **Frontend (Nginx SPA + Reverse Proxy)**: `http://localhost:3000` (configurable via `FRONTEND_PORT`, maps to non-root container port `8080` and proxies `/api/`, `/.well-known/`, and non-HTML `/clusters*` requests, including SSE and WebSockets, to `backend:8000`)
- **Backend API**: `http://localhost:8000` (configurable via `BACKEND_PORT`, healthcheck `GET /api/auth/status`)
- **Optional Redis Cache (`--profile scale`)**: Set `REDIS_URL=redis://redis:6379/0` in `.env` and start with:

```bash
docker compose --profile scale up -d --build
```

### Runtime Config Injection (`/runtime-config.js`)
The frontend container injects `window.__TESSERAK_CONFIG__` into `/usr/share/nginx/html/runtime-config.js` at startup via `frontend/docker-entrypoint.sh` (served with `Cache-Control: no-store, no-cache, must-revalidate` and loaded before the React bundle in `frontend/public/index.html`). `frontend/src/config/api.ts` (`getApiBaseUrl`, `getRuntimeAuth0Config`) and `frontend/src/auth/AuthContext.tsx` read `TESSERAK_API_URL`, `TESSERAK_AUTH0_DOMAIN`, `TESSERAK_AUTH0_CLIENT_ID`, and `TESSERAK_AUTH0_AUDIENCE` dynamically at boot (falling back to `REACT_APP_*` when unset), so a single image works across localhost and EC2 without rebuilding.

### Public HTTPS Deployment (GCP / EC2 + Custom Domain)
1. Configure a DNS `A` record for your subdomain (e.g., `app.technophilesworld.com`) pointing to your VM's static public IP, and allow inbound TCP ports `80` and `443` in your cloud firewall (keep `3000`, `8000`, and `5432` closed externally).
2. Generate strong secrets (`TESSERAK_SESSION_SECRET=$(openssl rand -hex 32)` and `POSTGRES_PASSWORD`) and put the **literal values** into `.env` (**back up `TESSERAK_SESSION_SECRET` and never change it after deployment**, as it wraps per-org Data Encryption Keys and OIDC keys in PostgreSQL). `docker-compose.prod.yml` pins `TESSERAK_ALLOW_DEV_HEADER_AUTH=false` so Auth0 JWT or signed Tesserak email tokens are always required. Set `FRONTEND_BIND_ADDR=127.0.0.1` and `BACKEND_BIND_ADDR=127.0.0.1`, and set `DOMAIN`, `ACME_EMAIL`, `FRONTEND_URL`, `CORS_ALLOWED_ORIGINS`, and `TESSERAK_OIDC_ISSUER_URL` to your HTTPS origin (`https://app.technophilesworld.com`). Leave `TESSERAK_API_URL` empty to route API, SSE, OIDC, and WebSocket traffic through Nginx + Caddy on the same origin.
3. If using Auth0, configure `TESSERAK_AUTH0_DOMAIN`, `TESSERAK_AUTH0_CLIENT_ID`, **and** `TESSERAK_AUTH0_AUDIENCE` (e.g., `https://api.tesserak.local`) in `.env` — **both domain and audience are required** to activate backend Auth0 RS256 JWKS API verification (including enterprise enrolled cluster access via `TESSERAK_CLUSTER_ACCESS_FILE`). `docker-compose.yml` wires `TESSERAK_AUTH0_DOMAIN` and `TESSERAK_AUTH0_AUDIENCE` (with fallback to `AUTH0_DOMAIN` / `AUTH0_AUDIENCE`) identically across both the React SPA (`frontend`) and FastAPI (`backend`) containers; Auth0 `/userinfo` is only used to enrich `email_verified: true` emails when a verified RS256 JWT omits `email`, never to authenticate un-audienced opaque tokens. Add `https://app.technophilesworld.com` to Auth0 Allowed Callback/Logout/Web Origins & CORS.
4. Start the stack with the Caddy HTTPS overlay (`docker-compose.prod.yml`):

```bash
docker compose -f docker-compose.yml -f docker-compose.prod.yml up -d --build
```

---

## Getting Started (Local Dev Without Docker)

### 1. Environment Configuration

Copy the environment templates and fill in any optional Auth0 or catalog credentials:

```bash
cp backend/.env.example backend/.env
cp frontend/.env.example frontend/.env
```

Key backend variables (`backend/.env`):
- `DATABASE_URL`: PostgreSQL connection string (required; fails fast on startup if unset).
- `TESSERAK_ALLOW_DEV_HEADER_AUTH`: Explicit dev-only opt-in (`false` by default) allowing unauthenticated `X-User-Email` / fallback requests when Auth0 is unconfigured; must remain `false` in production.
- `TESSERAK_ENCRYPTION_KEY`: Optional custom Fernet key for encrypting stored AWS/integration secrets.
- `TESSERAK_CATALOG_AWS_ACCESS_KEY_ID`, `TESSERAK_CATALOG_AWS_SECRET_ACCESS_KEY`, `TESSERAK_CATALOG_AWS_REGION`: Optional read-only IAM credentials used for global AWS catalog endpoints (`eks-versions`, `addon-versions`, `eks-ami`, `eks-instance-types`).
- `TESSERAK_ASSUME_ROLE_ACCESS_KEY_ID`, `TESSERAK_ASSUME_ROLE_SECRET_ACCESS_KEY`, `TESSERAK_ASSUME_ROLE_SESSION_TOKEN`, `TESSERAK_DEFAULT_AWS_REGION`: Optional base AWS caller credentials and default region for cross-account `sts:AssumeRole` connectors (`iam_role`).
- `TESSERAK_CFN_TEMPLATE_S3_URL`, `TESSERAK_OIDC_ISSUER_URL`, `TESSERAK_ENABLE_HOST_ROLE`: Optional HTTPS S3 CloudFormation Quick-Create URL for `tesserak-aws-role.yml`, public HTTPS OIDC issuer URL (no trailing slash) for `oidc_role`, and explicit opt-in flag (`false` by default) for `host_role` connectors.
- `TESSERAK_AUTH0_DOMAIN` / `AUTH0_DOMAIN`, `TESSERAK_AUTH0_AUDIENCE` / `AUTH0_AUDIENCE`: Auth0 API verification settings (`TESSERAK_AUTH0_*` takes precedence over `AUTH0_*` aliases; both domain and audience are required to enable backend Auth0 RS256 JWKS verification, including `TESSERAK_CLUSTER_ACCESS_FILE` enrolled access — `/userinfo` only enriches `email_verified: true` emails on verified RS256 JWTs that omit `email`).
- `TESSERAK_GCP_ALLOWED_HOSTS`, `TESSERAK_GITLAB_ALLOWED_HOSTS`: Optional comma-separated host allowlists extending the built-in endpoints that integration credential verification may contact (`gcp` defaults to `oauth2.googleapis.com`, `www.googleapis.com`, `accounts.google.com`; `gitlab` to `gitlab.com`). Verification requires `https` and a listed host, so a self-hosted GitLab or a non-Google GCP `token_uri` (on-prem OAuth proxy, workload identity federation) will not verify until its host is added here; plain-`http` bases are always rejected because the GitLab branch sends `PRIVATE-TOKEN` in a request header.
- `SMTP_HOST`, `SMTP_PORT`, `SMTP_USER`, `SMTP_PASSWORD`, `SMTP_FROM`, `SMTP_USE_TLS`: Optional SMTP settings for sending 6-digit email signup OTP codes (when `SMTP_HOST` is unset locally, the UI displays a preview OTP code for development).
- `CORS_ALLOWED_ORIGINS`, `FRONTEND_URL`, `CORS_ALLOW_ORIGIN_REGEX`: Optional CORS settings when accessing Tesserak from forwarded VS Code DevTunnels, custom frontend domains, or reverse proxies.

Key frontend variables (`frontend/.env`):
- `REACT_APP_API_URL`: Optional explicit backend base URL (defaults to `http://localhost:8000` on localhost and same-origin proxied paths `/api/...` when served over a remote tunnel/domain via `"proxy"` in `frontend/package.json`).
- `REACT_APP_AUTH0_DOMAIN`, `REACT_APP_AUTH0_CLIENT_ID`, `REACT_APP_AUTH0_AUDIENCE`: Optional Auth0 SPA settings.

### 2. Start the Backend (`http://localhost:8000`)

```bash
cd backend
pip install -r requirements.txt
python3 -m uvicorn main:app --reload --host 0.0.0.0 --port 8000
```

Interactive OpenAPI documentation is available at `http://localhost:8000/docs`.

### 3. Start the Frontend (`http://localhost:3000`)

Use `--legacy-peer-deps` because `@mui/lab` peer ranges predate React 19:

```bash
cd frontend
npm install --legacy-peer-deps
BROWSER=none npm start
```

Open `http://localhost:3000` in your browser.

---

## Verification & Testing

### Backend Unit & Regression Tests

```bash
python3 -m unittest discover -s backend -p "test_*.py" -v
```

### Frontend TypeScript Check & Jest Suite

```bash
cd frontend
npx tsc --noEmit
CI=true npm test -- --watchAll=false
```

---

## API Overview

| Method & Path | Purpose |
| :--- | :--- |
| `GET /` / `GET /api/auth/status` | Service health & Auth0 status |
| `GET /api/orgs` / `POST /api/orgs` / `PATCH /api/orgs/{org_id}` / `PUT /api/orgs/{org_id}/default` / `DELETE /api/orgs/{org_id}` | Multi-tenant workspace list, create, update, default preference (`users.default_org_id`), and atomic deletion |
| `POST /api/orgs/{org_id}/export` / `POST /api/orgs/import` | Export/import `tesserak.org.bundle/v1` workspace backups (passphrase-encrypted or redacted) |
| `GET/PATCH/DELETE /api/orgs/{org_id}/members*` | List members, update base roles, and remove organization members |
| `GET/POST/DELETE /api/orgs/{org_id}/invites*` / `GET /api/orgs/invites/pending` / `POST /api/orgs/invites/accept` | Manage organization team invites and accept pending invitations |
| `GET/POST/PATCH/DELETE /api/orgs/{org_id}/groups*` | Manage RBAC groups and group member assignments |
| `GET/POST/PATCH/DELETE /api/orgs/{org_id}/policies*` & `.../policy-bindings*` | Manage custom allow/deny RBAC policies and user/group bindings |
| `GET /api/orgs/{org_id}/access/me` / `GET /api/orgs/{org_id}/access/preview` | Inspect caller effective permissions or preview effective permissions for any member |
| `GET /api/overview` | Platform overview counters and recent activity |
| `GET /api/aws/eks-versions` | Supported EKS Kubernetes versions (hybrid cached) |
| `GET /api/aws/addon-versions/{eks_version}` | Default add-on versions for a Kubernetes release |
| `GET /api/aws/eks-ami/{account_id}/{region}` | Recommended EKS AMI ID via SSM Parameter Store |
| `GET /api/aws/eks-instance-types/{account_id}/{region}` | Cached/live EC2 instance catalog compatible with AMI type |
| `GET /api/aws/regions/{account_id}` | Regions for the selected AWS connector |
| `GET /api/aws/vpcs/{account_id}/{region}` | VPCs in account/region |
| `GET /api/aws/zones/{account_id}/{region}` | Availability Zones in account/region |
| `GET /api/aws/subnets/{account_id}/{region}/{vpc_id}` | Subnets for a VPC (`isPublic` plus the raw `mapPublicIpOnLaunch` attribute EKS keys its public-IP rule off) |
| `POST /api/vpc` | Create VPC + subnets + Internet Gateway |
| `GET /.well-known/openid-configuration` / `GET /.well-known/jwks.json` | Public OIDC discovery & RS256 JWKS for AWS IAM Web Identity Federation |
| `GET /api/connections/onboarding-config` / `oidc-bundle` / `cloudformation-template` | Guided IAM Role & OIDC onboarding metadata, static OIDC bundle, and CFN YAML download |
| `POST /api/connections` / `GET /api/connections` / `PATCH /api/connections/{connection_id}` / `POST /api/connections/test` / `GET /api/connections/status` / `DELETE /api/connections/{connection_id}` | Manage and test multi-method AWS connectors (`ConnectionPublic`). One connector per AWS account is enforced globally: `409` when the verified account already backs a connector in this workspace or another one. `POST /api/connections/test` also accepts `?connectionId=<id>` and returns `alreadyConnected` / `conflictScope` / `conflictMessage` so the form warns before saving |
| `GET /clusters` / `POST /clusters` / `GET /clusters/{cluster_name}` / `POST /clusters/{cluster_name}/sync` / `DELETE /clusters/{cluster_name}` | EKS cluster CRUD, reconciliation, support classification, and 7-day soft-delete audit list |
| `GET /clusters/{cluster_name}/support` | Support-period classification for one cluster (`standard`, `standard_ending`, `extended`, `ending`, `expired`, `unknown`) |
| `GET /clusters/{cluster_name}/upgrade-plan` / `POST .../upgrade` / `GET .../upgrade-status` | Live one-minor-hop upgrade plan (control plane, node groups, add-ons), control-plane upgrade start, and AWS update status polling |
| `POST /clusters/{cluster_name}/nodegroups/{nodegroup_name}/upgrade` / `POST /clusters/{cluster_name}/addons/upgrade` | Upgrade or roll back a managed node group, or update an AWS EKS add-on (`resolveConflicts=PRESERVE` by default, forwarding existing `configurationValues`) |
| `GET /clusters/{cluster_name}/rollback-plan` / `POST /clusters/{cluster_name}/rollback` | 7-day rollback eligibility check (node groups, add-ons, extended-support policy, in-progress states) and control-plane rollback |
| `POST /clusters/{cluster_name}/nodegroups` / `PATCH /clusters/{cluster_name}/nodegroups/{nodegroup_name}` / `DELETE /clusters/{cluster_name}/nodegroups/{nodegroup_name}` | Managed node group creation, partial update (scaling, labels, taints, tags, update config, auto repair), and deletion |
| `POST /clusters/{cluster_name}/pods/{namespace}/{pod_name}/restart` / `DELETE /clusters/{cluster_name}/pods/{namespace}/{pod_name}` / `GET /clusters/{cluster_name}/pods/{namespace}/{pod_name}/events` | Restart, delete, or stream live Kubernetes events for a pod in an EKS cluster |
| `POST /clusters/{cluster_name}/community-addons` / `GET /clusters/{cluster_name}/community-addons/{addon_id}/details` / `DELETE /clusters/{cluster_name}/community-addons/{addon_id}` | Install, inspect logs/events/values/ingress endpoints, or uninstall Helm community add-ons |
| `GET /api/resources` / `POST /api/resources` / `DELETE /api/resources/{id}` / `POST /api/resources/{id}/drift-check` | Live AWS resource discovery, provisioning, and drift remediation. `DELETE` classifies the target from its own identifier and returns `409` when the `gr-prod-delete-lock` guardrail is enabled; it accepts no `environment` query parameter |
| `GET /api/guardrails*` / `POST /api/approvals/{id}/decision` | Policy guardrails & approval queue |
| `GET /api/pipelines` / `POST /api/pipelines` / `POST /api/pipelines/{id}/trigger` / `DELETE /api/pipelines/{id}` | GitOps pipeline CRUD, execution, and cluster cleanup |
| `GET /api/integrations` / `POST /api/integrations` / `POST /api/integrations/{id}/test` / `DELETE /api/integrations/{id}` | Third-party integrations |
| `GET /api/kubernetes/{account_id}/{region}/{cluster_name}/access-policies` / `GET .../access-status` | Selectable EKS access tiers (`view`, `admin`, `cluster_admin`) and owner-only live connector access-entry status |
| `POST /api/kubernetes/{account_id}/{region}/{cluster_name}/grant-access` / `DELETE .../grant-access` | Grant (or revoke) the workspace connector role's EKS access entry; workspace owner only, `409` + `eksctl`/`aws-auth` guidance for `CONFIG_MAP` clusters |
| `GET /api/kubernetes/{account_id}/{region}/{cluster_name}/access-audit` | Recent `cluster_access_audit_logs` entries for one cluster |
