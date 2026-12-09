from __future__ import annotations

from datetime import datetime, timezone
from typing import Any, Dict, Optional, Tuple
import asyncio
import base64
import inspect
import json
import os
import subprocess
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request

import boto3

from connections import resolve_connection_credentials_sync


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).replace(tzinfo=None).isoformat() + "Z"


# --------------------------------------------------------------------------
# Outbound-fetch controls for caller-chosen integration endpoints.
#
# verify_integration_credentials derives its outbound URL from caller-supplied
# integration data: serviceAccountJson.token_uri for gcp, the endpoint field for
# gitlab. urllib.request.urlopen accepts the file:// scheme, so without a scheme
# check a caller holding integrations:write could make the backend read a local
# file as its service user and reflect the contents back through the HTTP 400
# detail. Every caller-chosen URL is therefore validated before it is built, and
# no raw upstream body is ever echoed to the caller.
# --------------------------------------------------------------------------

_UPSTREAM_ERROR_MAX_CHARS = 200

# Documented provider hosts. Operators of self-hosted providers extend this with
# TESSERAK_<PROVIDER>_ALLOWED_HOSTS. The merged set is never empty for a known
# provider, so an unset env var can never turn the host check into a no-op.
_PROVIDER_ALLOWED_HOSTS: Dict[str, Tuple[str, ...]] = {
    "gcp": ("oauth2.googleapis.com", "www.googleapis.com", "accounts.google.com"),
    "gitlab": ("gitlab.com",),
}


def _operator_allowed_hosts(provider: str) -> Tuple[str, ...]:
    """Hosts an operator has approved for a provider, e.g. TESSERAK_GITLAB_ALLOWED_HOSTS=gitlab.internal."""
    raw = os.getenv("TESSERAK_%s_ALLOWED_HOSTS" % provider.upper(), "").strip()
    return tuple(host.strip().lower() for host in raw.split(",") if host.strip())


def _validate_outbound_url(url: str, provider: str) -> str:
    """Reject any integration endpoint that is not https to an allowlisted host.

    Raises ValueError before the request is built, so a rejected URL never
    reaches urlopen. https is required even for self-hosted providers: the
    gitlab branch sends the caller's PRIVATE-TOKEN header, which must not cross
    the network in cleartext.
    """
    parsed = urllib.parse.urlparse((url or "").strip())
    if parsed.scheme != "https":
        raise ValueError(
            f"{provider} integration endpoint must use https (got scheme '{parsed.scheme or 'none'}')."
        )
    hostname = (parsed.hostname or "").lower()
    if not hostname:
        raise ValueError(f"{provider} integration endpoint is missing a host.")
    allowed = set(_PROVIDER_ALLOWED_HOSTS.get(provider, ())) | set(_operator_allowed_hosts(provider))
    if hostname not in allowed:
        raise ValueError(
            f"{provider} integration endpoint host '{hostname}' is not an allowed host."
        )
    return url


def _normalize_provider_base(raw: Optional[str], default_base: str) -> str:
    """Normalise an operator-supplied base URL to absolute form.

    Only prefixes https:// when the value carries no scheme at all. A value that
    already names a scheme is returned untouched so _validate_outbound_url can
    reject it explicitly — prefixing onto a value that already has one would
    produce e.g. "https://http://gitlab.internal", which urlparse reads as
    host "http" and which would therefore slip past a scheme check.
    """
    base = (raw or "").strip().rstrip("/")
    if not base:
        base = default_base
    if urllib.parse.urlparse(base).scheme:
        return base
    return f"https://{base}"


def _upstream_error(body: Any, keys: Tuple[str, ...]) -> str:
    """Render an upstream failure without echoing a raw upstream body.

    A non-JSON upstream response is attacker-influenced text (or, on a
    caller-chosen file:// URL, the contents of a local file), so reflecting it
    verbatim turned credential verification into a read primitive. Only the
    provider's own structured error fields are surfaced, and they are truncated.
    """
    if not isinstance(body, dict):
        return ""
    for key in keys:
        value = body.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()[:_UPSTREAM_ERROR_MAX_CHARS]
        if isinstance(value, list):
            joined = ", ".join(
                str(item.get("message") or item) for item in value if isinstance(item, (dict, str))
            )
            if joined.strip():
                return joined[:_UPSTREAM_ERROR_MAX_CHARS]
    return ""


def http_json_request(
    url: str,
    method: str = "GET",
    headers: Optional[Dict[str, str]] = None,
    json_body: Optional[Dict[str, Any]] = None,
    form_body: Optional[Dict[str, str]] = None,
    timeout: int = 12,
) -> Tuple[int, Any, int]:
    req_headers = {"User-Agent": "Tesserak-ControlPlane/1.0", **(headers or {})}
    data: Optional[bytes] = None
    if json_body is not None:
        req_headers.setdefault("Content-Type", "application/json")
        data = json.dumps(json_body).encode("utf-8")
    elif form_body is not None:
        req_headers.setdefault("Content-Type", "application/x-www-form-urlencoded")
        data = urllib.parse.urlencode(form_body).encode("utf-8")

    req = urllib.request.Request(url, data=data, headers=req_headers, method=method)
    start = time.perf_counter()
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read().decode("utf-8", errors="replace")
            elapsed = max(1, int((time.perf_counter() - start) * 1000))
            try:
                return resp.status, json.loads(raw), elapsed
            except Exception:
                return resp.status, raw, elapsed
    except urllib.error.HTTPError as err:
        raw = err.read().decode("utf-8", errors="replace")
        elapsed = max(1, int((time.perf_counter() - start) * 1000))
        try:
            return err.code, json.loads(raw), elapsed
        except Exception:
            return err.code, raw, elapsed
    except Exception as exc:
        elapsed = max(1, int((time.perf_counter() - start) * 1000))
        return 0, {"error": str(exc)}, elapsed


def mask_secret(secret: str) -> str:
    clean = (secret or "").strip()
    if not clean:
        return "Inherited from AWS IAM"
    if len(clean) <= 8:
        return "••••••••"
    return f"{clean[:4]}••••••••{clean[-4:]}"


def _b64url(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def _sign_rs256_with_openssl(signing_input: bytes, private_key_pem: str) -> bytes:
    with tempfile.NamedTemporaryFile("w", suffix=".pem", delete=False) as kf:
        kf.write(private_key_pem)
        key_path = kf.name
    try:
        proc = subprocess.run(
            ["/usr/bin/openssl", "dgst", "-sha256", "-sign", key_path],
            input=signing_input,
            capture_output=True,
            timeout=10,
            check=False,
        )
        if proc.returncode != 0:
            err = proc.stderr.decode("utf-8", errors="replace").strip()
            raise ValueError(f"Invalid GCP private key format: {err or 'OpenSSL signing failed'}")
        return proc.stdout
    finally:
        if os.path.exists(key_path):
            os.remove(key_path)


async def verify_integration_credentials(
    provider: str,
    category: str,
    scope: str,
    secret: str,
    endpoint: Optional[str] = None,
    username: Optional[str] = None,
    access_key: Optional[str] = None,
    secret_key: Optional[str] = None,
    region: Optional[str] = None,
    connection_manager: Any = None,
    user_email: str = "",
    org_id: Optional[str] = None,
    use_active_connector: Optional[bool] = None,
) -> Dict[str, Any]:
    """
    Validate credentials directly against the real external provider API or AWS SDK.
    Raises ValueError with exact upstream errors when credentials are missing, dummy, or invalid.
    """
    prov = provider.strip().lower()
    token = (secret or "").strip()

    if prov == "github":
        if not token:
            raise ValueError("GitHub Personal Access Token (PAT) is required.")
        status, body, latency = http_json_request(
            "https://api.github.com/user",
            headers={
                "Authorization": f"Bearer {token}",
                "Accept": "application/vnd.github+json",
            },
        )
        if status != 200 or not isinstance(body, dict) or not body.get("login"):
            msg = _upstream_error(body, ("message",))
            raise ValueError(f"GitHub rejected token (HTTP {status}): {msg}")

        login = body["login"]
        resolved_scope = scope.strip() or f"github.com/{login}"
        metadata: Dict[str, Any] = {"login": login, "userUrl": body.get("html_url")}

        repo_slug = scope.strip().replace("https://github.com/", "").strip("/")
        if "/" in repo_slug and not repo_slug.startswith("github.com"):
            r_status, r_body, _ = http_json_request(
                f"https://api.github.com/repos/{repo_slug}",
                headers={"Authorization": f"Bearer {token}", "Accept": "application/vnd.github+json"},
            )
            if r_status != 200:
                msg = _upstream_error(r_body, ("message",))
                raise ValueError(f"GitHub repository '{repo_slug}' not accessible (HTTP {r_status}): {msg}")
            metadata["verifiedRepo"] = r_body.get("full_name")
            resolved_scope = f"github.com/{r_body.get('full_name')}"
        else:
            r_status, r_body, _ = http_json_request(
                "https://api.github.com/user/repos?per_page=10&sort=updated",
                headers={"Authorization": f"Bearer {token}", "Accept": "application/vnd.github+json"},
            )
            if r_status == 200 and isinstance(r_body, list):
                metadata["reposSample"] = [r.get("full_name") for r in r_body if isinstance(r, dict)]

        return {
            "scope": resolved_scope,
            "credentialHint": mask_secret(token),
            "latencyMs": latency,
            "metadata": metadata,
            "secretPayload": {"token": token, "login": login},
        }

    if prov == "gitlab":
        if not token:
            raise ValueError("GitLab Personal / Project Access Token is required.")
        base = _normalize_provider_base(endpoint, "https://gitlab.com")
        _validate_outbound_url(f"{base}/api/v4/user", "gitlab")
        status, body, latency = http_json_request(
            f"{base}/api/v4/user",
            headers={"PRIVATE-TOKEN": token},
        )
        if status != 200 or not isinstance(body, dict) or not body.get("username"):
            msg = _upstream_error(body, ("message", "error"))
            raise ValueError(f"GitLab rejected token at {base} (HTTP {status}): {msg}")
        gl_user = body["username"]
        return {
            "scope": scope.strip() or f"{base}/{gl_user}",
            "credentialHint": mask_secret(token),
            "latencyMs": latency,
            "metadata": {"username": gl_user, "baseUrl": base},
            "secretPayload": {"token": token, "username": gl_user, "baseUrl": base},
        }

    if prov == "dockerhub":
        docker_user = (username or scope or "").strip().split("/")[-1]
        if not docker_user or not token:
            raise ValueError("Docker Hub username and access token/password are required.")
        status, body, latency = http_json_request(
            "https://hub.docker.com/v2/users/login",
            method="POST",
            json_body={"username": docker_user, "password": token},
        )
        if status != 200 or not isinstance(body, dict) or not body.get("token"):
            detail = _upstream_error(body, ("detail",))
            raise ValueError(f"Docker Hub authentication failed (HTTP {status}): {detail or 'Invalid credentials'}")

        r_status, r_body, _ = http_json_request(
            f"https://hub.docker.com/v2/repositories/{urllib.parse.quote(docker_user)}/?page_size=10",
            headers={"Authorization": f"JWT {body['token']}"},
        )
        repo_names = []
        if r_status == 200 and isinstance(r_body, dict):
            repo_names = [f"{docker_user}/{r.get('name')}" for r in r_body.get("results", [])]

        return {
            "scope": f"docker.io/{docker_user} · {len(repo_names)} repos listed",
            "credentialHint": mask_secret(token),
            "latencyMs": latency,
            "metadata": {"username": docker_user, "reposSample": repo_names},
            "secretPayload": {"username": docker_user, "token": token},
        }

    if prov == "cloudflare":
        if not token:
            raise ValueError("Cloudflare API Token is required.")
        status, body, latency = http_json_request(
            "https://api.cloudflare.com/client/v4/user/tokens/verify",
            headers={"Authorization": f"Bearer {token}"},
        )
        if status != 200 or not isinstance(body, dict) or not body.get("success"):
            errs = _upstream_error(body, ("errors",))
            raise ValueError(f"Cloudflare rejected API token (HTTP {status}): {errs}")

        z_status, z_body, _ = http_json_request(
            "https://api.cloudflare.com/client/v4/zones?per_page=10",
            headers={"Authorization": f"Bearer {token}"},
        )
        zones = []
        if z_status == 200 and isinstance(z_body, dict) and z_body.get("success"):
            zones = [z.get("name") for z in z_body.get("result", [])]

        return {
            "scope": scope.strip() or (", ".join(zones) if zones else "Token verified (no zones scoped)"),
            "credentialHint": mask_secret(token),
            "latencyMs": latency,
            "metadata": {"tokenStatus": body.get("result", {}).get("status"), "zones": zones},
            "secretPayload": {"token": token},
        }

    if prov == "gcp":
        if not token:
            raise ValueError("GCP Service Account JSON is required.")
        try:
            sa = json.loads(token)
        except json.JSONDecodeError as exc:
            raise ValueError(f"Invalid Service Account JSON: {exc}") from exc

        for req_key in ("client_email", "private_key", "project_id"):
            if not sa.get(req_key):
                raise ValueError(f"GCP Service Account JSON missing required field '{req_key}'.")

        token_uri = _validate_outbound_url(
            sa.get("token_uri") or "https://oauth2.googleapis.com/token", "gcp"
        )
        now = int(time.time())
        header = _b64url(json.dumps({"alg": "RS256", "typ": "JWT"}).encode("utf-8"))
        claim = _b64url(
            json.dumps(
                {
                    "iss": sa["client_email"],
                    "scope": "https://www.googleapis.com/auth/cloud-platform",
                    "aud": token_uri,
                    "exp": now + 3600,
                    "iat": now,
                }
            ).encode("utf-8")
        )
        signing_input = f"{header}.{claim}".encode("ascii")
        sig = _b64url(_sign_rs256_with_openssl(signing_input, sa["private_key"]))
        assertion = f"{header}.{claim}.{sig}"

        status, body, latency = http_json_request(
            token_uri,
            method="POST",
            form_body={
                "grant_type": "urn:ietf:params:oauth:grant-type:jwt-bearer",
                "assertion": assertion,
            },
        )
        if status != 200 or not isinstance(body, dict) or not body.get("access_token"):
            msg = _upstream_error(body, ("error_description", "error"))
            raise ValueError(f"GCP OAuth2 token exchange failed (HTTP {status}): {msg}")

        return {
            "scope": f"project:{sa['project_id']} · {sa['client_email']}",
            "credentialHint": mask_secret(sa.get("private_key_id") or sa["client_email"]),
            "latencyMs": latency,
            "metadata": {"projectId": sa["project_id"], "clientEmail": sa["client_email"]},
            "secretPayload": {"serviceAccountJson": token},
        }

    if prov in ("aws-ecr", "aws-secrets", "aws"):
        ak = (access_key or "").strip()
        sk = (secret_key or "").strip()
        reg = (region or "").strip()
        inherit_connector = bool(use_active_connector) or (use_active_connector is None and not (ak and sk))

        conn = None
        if inherit_connector and connection_manager is not None and user_email:
            conn = (
                await connection_manager.get_active_connection(user_email, org_id=org_id)
                if org_id is not None
                else await connection_manager.get_active_connection(user_email)
            )

        if inherit_connector:
            if not conn:
                raise ValueError(
                    "AWS Access Key + Secret Key are required (or connect an AWS IAM account first)."
                )
            reg = reg or getattr(conn, "region", None) or "us-east-1"
        elif not ak or not sk:
            raise ValueError(
                "AWS Access Key + Secret Key are required (or connect an AWS IAM account first)."
            )
        else:
            reg = reg or "us-east-1"

        effective_org = (org_id or getattr(conn, "orgId", None) or "").strip() or None
        start = time.perf_counter()
        try:
            if inherit_connector:
                if hasattr(connection_manager, "resolve_credentials"):
                    try:
                        resolve_kwargs: Dict[str, Any] = {"region": reg}
                        try:
                            sig = inspect.signature(connection_manager.resolve_credentials)
                            if "org_id" in sig.parameters or any(
                                p.kind == inspect.Parameter.VAR_KEYWORD
                                for p in sig.parameters.values()
                            ):
                                resolve_kwargs["org_id"] = effective_org
                        except (TypeError, ValueError):
                            pass
                        creds = await connection_manager.resolve_credentials(conn, **resolve_kwargs)
                    except ValueError:
                        creds = await asyncio.to_thread(
                            resolve_connection_credentials_sync,
                            conn,
                            region=reg,
                            connection_manager=connection_manager,
                            allow_raw_fallback=True,
                            org_id=effective_org,
                        )
                else:
                    creds = await asyncio.to_thread(
                        resolve_connection_credentials_sync,
                        conn,
                        region=reg,
                        connection_manager=connection_manager,
                        allow_raw_fallback=True,
                        org_id=effective_org,
                    )
                reg = creds.region or reg
                session_kwargs: Dict[str, Any] = {"region_name": reg}
                if creds.access_key is not None:
                    session_kwargs["aws_access_key_id"] = creds.access_key
                if creds.secret_key is not None:
                    session_kwargs["aws_secret_access_key"] = creds.secret_key
                if creds.session_token:
                    session_kwargs["aws_session_token"] = creds.session_token
                auth_method = creds.auth_method
                if auth_method == "access_key" and getattr(conn, "accessKey", ""):
                    credential_hint = mask_secret(conn.accessKey)
                elif auth_method in ("iam_role", "oidc_role"):
                    role_arn = (getattr(conn, "roleArn", None) or "").strip()
                    role_name = role_arn.rsplit("/", 1)[-1] if "/" in role_arn else role_arn
                    credential_hint = (
                        f"Inherited ({auth_method}: {role_name})"
                        if role_name
                        else f"Inherited ({auth_method})"
                    )
                elif auth_method == "host_role":
                    credential_hint = "Inherited (host_role)"
                else:
                    credential_hint = "Inherited from AWS IAM"
                secret_payload: Dict[str, Any] = {"useActiveConnector": True, "region": reg}
            else:
                session_kwargs = {
                    "aws_access_key_id": ak,
                    "aws_secret_access_key": sk,
                    "region_name": reg,
                }
                auth_method = "access_key"
                credential_hint = mask_secret(ak)
                secret_payload = {"accessKey": ak, "secretKey": sk, "region": reg}

            session = boto3.Session(**session_kwargs)
            account_id = session.client("sts").get_caller_identity()["Account"]
            metadata: Dict[str, Any] = {
                "accountId": account_id,
                "region": reg,
                "authMethod": auth_method,
                "inheritedConnector": inherit_connector,
            }

            if prov == "aws-ecr":
                repos_resp = session.client("ecr").describe_repositories(maxResults=25)
                repos = repos_resp.get("repositories", [])
                metadata["repositories"] = [r.get("repositoryName") for r in repos]
                resolved_scope = f"{reg} · {account_id}.dkr.ecr ({len(repos)} repos)"
            elif prov == "aws-secrets":
                sec_resp = session.client("secretsmanager").list_secrets(MaxResults=20)
                secrets = sec_resp.get("SecretList", [])
                metadata["secretsCount"] = len(secrets)
                resolved_scope = f"{reg} · {len(secrets)} Secrets Verified"
            else:
                resolved_scope = f"{reg} · Account {account_id}"

            latency = max(1, int((time.perf_counter() - start) * 1000))
        except Exception as exc:
            raise ValueError(f"AWS SDK verification failed: {exc}") from exc

        return {
            "scope": resolved_scope,
            "credentialHint": credential_hint,
            "latencyMs": latency,
            "metadata": metadata,
            "secretPayload": secret_payload,
        }

    raise ValueError(f"Unsupported integration provider '{provider}'. Supported: github, gitlab, aws-ecr, aws-secrets, dockerhub, cloudflare, gcp.")
