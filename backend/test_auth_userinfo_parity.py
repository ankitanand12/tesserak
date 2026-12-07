"""Unit tests for Milestone M2: Auth0 env fallback, /userinfo verification & enrichment, and prod error/status parity."""
from __future__ import annotations

import asyncio
import os
import sys
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

sys.path.insert(0, str(Path(__file__).resolve().parent))

from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient
import httpx
from sqlalchemy.exc import SQLAlchemyError
from starlette.requests import Request

import auth
import cluster_access as ca
import connections
from db import (
    AwsConnectionRecord,
    DatabaseManager,
    OrgMembershipRecord,
    OrganizationRecord,
    UserIdentityLinkRecord,
    _slugify_org_label,
)
import org_context
import rbac_policy
import resources_service
import tesserak_router


def _make_request(token: str | None = None, extra_headers: list[tuple[bytes, bytes]] | None = None) -> Request:
    headers: list[tuple[bytes, bytes]] = []
    if token is not None:
        headers.append((b"authorization", f"Bearer {token}".encode("utf-8")))
    if extra_headers:
        headers.extend(extra_headers)
    return Request(
        {
            "type": "http",
            "scheme": "https",
            "app": FastAPI(),
            "http_version": "1.1",
            "method": "GET",
            "path": "/api/orgs",
            "query_string": b"",
            "server": ("app.example", 443),
            "headers": headers,
        }
    )


class AuthConfigAndStatusTests(unittest.TestCase):
    def test_domain_normalization_and_tesserak_env_fallbacks(self):
        self.assertEqual(auth._normalize_auth0_domain("https://tenant.us.auth0.com/"), "tenant.us.auth0.com")
        self.assertEqual(auth._normalize_auth0_domain("HTTP://tenant.eu.auth0.com///"), "tenant.eu.auth0.com")
        self.assertEqual(auth._normalize_auth0_domain("https://your-tenant.us.auth0.com"), "")
        self.assertEqual(auth._normalize_auth0_domain("   "), "")

        with patch.object(auth, "AUTH0_DOMAIN", auth._INITIAL_AUTH0_DOMAIN), \
             patch.object(auth, "AUTH0_AUDIENCE", auth._INITIAL_AUTH0_AUDIENCE), \
             patch.dict(
                 os.environ,
                 {
                     "AUTH0_DOMAIN": "",
                     "TESSERAK_AUTH0_DOMAIN": "https://prod.us.auth0.com/",
                     "AUTH0_AUDIENCE": "",
                     "TESSERAK_AUTH0_AUDIENCE": "https://api.tesserak.local",
                 },
             ):
            self.assertEqual(auth.get_configured_auth0_domain(), "prod.us.auth0.com")
            self.assertEqual(auth.get_configured_auth0_audience(), "https://api.tesserak.local")

        # TESSERAK_AUTH0_* takes precedence over AUTH0_* when both are populated (matches Compose)
        with patch.object(auth, "AUTH0_DOMAIN", auth._INITIAL_AUTH0_DOMAIN), \
             patch.object(auth, "AUTH0_AUDIENCE", auth._INITIAL_AUTH0_AUDIENCE), \
             patch.dict(
                 os.environ,
                 {
                     "AUTH0_DOMAIN": "https://legacy.us.auth0.com/",
                     "TESSERAK_AUTH0_DOMAIN": "https://primary.us.auth0.com/",
                     "AUTH0_AUDIENCE": "https://legacy-api.example",
                     "TESSERAK_AUTH0_AUDIENCE": "https://primary-api.example",
                 },
             ):
            self.assertEqual(auth.get_configured_auth0_domain(), "primary.us.auth0.com")
            self.assertEqual(auth.get_configured_auth0_audience(), "https://primary-api.example")

        # Legacy AUTH0_* fallback still applies when TESSERAK_AUTH0_* is unset
        with patch.object(auth, "AUTH0_DOMAIN", auth._INITIAL_AUTH0_DOMAIN), \
             patch.object(auth, "AUTH0_AUDIENCE", auth._INITIAL_AUTH0_AUDIENCE), \
             patch.dict(
                 os.environ,
                 {
                     "AUTH0_DOMAIN": "https://legacy.us.auth0.com/",
                     "TESSERAK_AUTH0_DOMAIN": "",
                     "AUTH0_AUDIENCE": "https://legacy-api.example",
                     "TESSERAK_AUTH0_AUDIENCE": "",
                 },
             ):
            self.assertEqual(auth.get_configured_auth0_domain(), "legacy.us.auth0.com")
            self.assertEqual(auth.get_configured_auth0_audience(), "https://legacy-api.example")

        # Direct attribute patches (used in existing unit tests) take precedence
        with patch.object(auth, "AUTH0_DOMAIN", "https://patched.example/"), \
             patch.object(auth, "AUTH0_AUDIENCE", "https://patched-api.example"):
            self.assertEqual(auth.get_configured_auth0_domain(), "patched.example")
            self.assertEqual(auth.get_configured_auth0_audience(), "https://patched-api.example")

    def test_auth_status_endpoint_modes_and_flags(self):
        app = FastAPI()
        app.include_router(tesserak_router.public_router)
        client = TestClient(app)

        with patch.object(auth, "AUTH0_DOMAIN", auth._INITIAL_AUTH0_DOMAIN), \
             patch.object(auth, "AUTH0_AUDIENCE", auth._INITIAL_AUTH0_AUDIENCE):
            # 1. Auth0 mode requires BOTH domain and audience
            with patch.dict(
                os.environ,
                {
                    "AUTH0_DOMAIN": "",
                    "AUTH0_AUDIENCE": "",
                    "TESSERAK_AUTH0_DOMAIN": "https://sso.tesserak.example/",
                    "TESSERAK_AUTH0_AUDIENCE": "https://api.tesserak.local",
                    "TESSERAK_ALLOW_DEV_HEADER_AUTH": "false",
                },
            ):
                res = client.get("/api/auth/status")
                self.assertEqual(res.status_code, 200)
                body = res.json()
                self.assertTrue(body["auth0Configured"])
                self.assertTrue(body["domainConfigured"])
                self.assertTrue(body["audienceConfigured"])
                self.assertFalse(body["devHeaderAuthEnabled"])
                self.assertEqual(body["mode"], "auth0")

            # 2. Domain configured without audience -> auth0Configured is False (fail-closed, not auth0 mode)
            with patch.dict(
                os.environ,
                {
                    "AUTH0_DOMAIN": "",
                    "AUTH0_AUDIENCE": "",
                    "TESSERAK_AUTH0_DOMAIN": "https://sso.tesserak.example/",
                    "TESSERAK_AUTH0_AUDIENCE": "",
                    "TESSERAK_ALLOW_DEV_HEADER_AUTH": "false",
                },
            ):
                res = client.get("/api/auth/status")
                self.assertEqual(res.status_code, 200)
                body = res.json()
                self.assertFalse(body["auth0Configured"])
                self.assertTrue(body["domainConfigured"])
                self.assertFalse(body["audienceConfigured"])
                self.assertFalse(body["devHeaderAuthEnabled"])
                self.assertEqual(body["mode"], "email-session")

            # 3. Dev-header mode when Auth0 unset and dev header auth enabled
            with patch.dict(
                os.environ,
                {
                    "AUTH0_DOMAIN": "",
                    "AUTH0_AUDIENCE": "",
                    "TESSERAK_AUTH0_DOMAIN": "",
                    "TESSERAK_AUTH0_AUDIENCE": "",
                    "TESSERAK_ALLOW_DEV_HEADER_AUTH": "true",
                },
            ):
                res = client.get("/api/auth/status")
                self.assertEqual(res.status_code, 200)
                body = res.json()
                self.assertFalse(body["auth0Configured"])
                self.assertTrue(body["devHeaderAuthEnabled"])
                self.assertEqual(body["mode"], "dev-header")

            # 4. Email-session mode when Auth0 unset and dev header auth disabled
            with patch.dict(
                os.environ,
                {
                    "AUTH0_DOMAIN": "",
                    "AUTH0_AUDIENCE": "",
                    "TESSERAK_AUTH0_DOMAIN": "",
                    "TESSERAK_AUTH0_AUDIENCE": "",
                    "TESSERAK_ALLOW_DEV_HEADER_AUTH": "false",
                },
            ):
                res = client.get("/api/auth/status")
                self.assertEqual(res.status_code, 200)
                body = res.json()
                self.assertFalse(body["auth0Configured"])
                self.assertFalse(body["devHeaderAuthEnabled"])
                self.assertEqual(body["mode"], "email-session")


class UserinfoFetchAndEmailTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        auth._USERINFO_CACHE.clear()
        auth._USERINFO_FETCH_LOCKS.clear()
        auth._VERIFIED_JWT_CACHE.clear()
        auth._AUTH0_HTTP_CLIENTS.clear()

    def tearDown(self):
        auth._USERINFO_CACHE.clear()
        auth._USERINFO_FETCH_LOCKS.clear()
        auth._VERIFIED_JWT_CACHE.clear()
        auth._AUTH0_HTTP_CLIENTS.clear()

    def test_email_from_userinfo_requires_verified_email_and_skips_github_synthesis(self):
        self.assertEqual(
            auth._email_from_userinfo({"email": "Alice@Acme.IO", "email_verified": True, "sub": "google-oauth2|1"}),
            "alice@acme.io",
        )
        # Missing, non-boolean, or False email_verified is strictly rejected
        self.assertEqual(
            auth._email_from_userinfo({"email": "bob@acme.io", "sub": "auth0|2"}),
            "",
        )
        self.assertEqual(
            auth._email_from_userinfo({"email": "bob@acme.io", "email_verified": "true", "sub": "auth0|2"}),
            "",
        )
        self.assertEqual(
            auth._email_from_userinfo({"email": "bob@acme.io", "email_verified": 1, "sub": "auth0|2"}),
            "",
        )
        self.assertEqual(
            auth._email_from_userinfo({"email": "unverified@acme.io", "email_verified": False, "sub": "auth0|9"}),
            "",
        )
        # Mutable GitHub nickname never synthesizes @users.noreply.github.com
        self.assertEqual(
            auth._email_from_userinfo(
                {
                    "email": "unverified@acme.io",
                    "email_verified": False,
                    "sub": "github|9876",
                    "nickname": "Octo-Cat_99!",
                }
            ),
            "",
        )
        self.assertEqual(
            auth._email_from_userinfo({"sub": "github|9876", "nickname": "Octo-Cat_99!"}),
            "",
        )
        self.assertEqual(
            auth._email_from_userinfo({"sub": "google-oauth2|9", "nickname": "googuser"}),
            "",
        )

    async def test_fetch_auth0_userinfo_cache_ttl_lru_and_single_flight(self):
        calls: list[tuple[str, dict]] = []

        async def fake_get(url: str, headers: dict | None = None):
            calls.append((url, dict(headers or {})))
            await asyncio.sleep(0.02)
            resp = MagicMock()
            resp.status_code = 200
            resp.json.return_value = {"sub": "github|42", "nickname": "dev-user", "email": "dev@acme.io"}
            return resp

        fake_client = SimpleNamespace(is_closed=False, get=fake_get)
        loop_id = id(asyncio.get_running_loop())
        auth._AUTH0_HTTP_CLIENTS[loop_id] = fake_client  # type: ignore[assignment]

        # Concurrent requests share single-flight lock and only perform 1 HTTP GET
        res_a, res_b = await asyncio.gather(
            auth._fetch_auth0_userinfo("https://sso.example.com/", "tok-single-flight"),
            auth._fetch_auth0_userinfo("sso.example.com", "tok-single-flight"),
        )
        self.assertEqual(res_a, {"sub": "github|42", "nickname": "dev-user", "email": "dev@acme.io"})
        self.assertEqual(res_b, res_a)
        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0][0], "https://sso.example.com/userinfo")
        self.assertEqual(calls[0][1]["Authorization"], "Bearer tok-single-flight")

        # Subsequent call hits cache without HTTP call
        res_c = await auth._fetch_auth0_userinfo("sso.example.com", "tok-single-flight")
        self.assertEqual(res_c, res_a)
        self.assertEqual(len(calls), 1)

        # Expired entry re-fetches
        for k, (_, payload) in list(auth._USERINFO_CACHE.items()):
            auth._USERINFO_CACHE[k] = (time.monotonic() - 1.0, payload)
        res_d = await auth._fetch_auth0_userinfo("sso.example.com", "tok-single-flight")
        self.assertEqual(res_d, res_a)
        self.assertEqual(len(calls), 2)

        # LRU eviction bounds cache to _USERINFO_CACHE_MAX_ENTRIES (512)
        with patch.object(auth, "_USERINFO_CACHE_MAX_ENTRIES", 3):
            auth._USERINFO_CACHE.clear()
            for idx in range(5):
                await auth._fetch_auth0_userinfo("sso.example.com", f"tok-{idx}")
            self.assertEqual(len(auth._USERINFO_CACHE), 3)

    async def test_fetch_auth0_userinfo_errors_are_not_cached(self):
        statuses = [401, 200]

        async def fake_get(url: str, headers: dict | None = None):
            status = statuses.pop(0)
            if status == 401:
                resp = MagicMock()
                resp.status_code = 401
                return resp
            resp = MagicMock()
            resp.status_code = 200
            resp.json.return_value = {"sub": "auth0|recovered", "email": "rec@acme.io"}
            return resp

        fake_client = SimpleNamespace(is_closed=False, get=fake_get)
        auth._AUTH0_HTTP_CLIENTS[id(asyncio.get_running_loop())] = fake_client  # type: ignore[assignment]

        first = await auth._fetch_auth0_userinfo("sso.example.com", "tok-retry")
        self.assertIsNone(first)
        second = await auth._fetch_auth0_userinfo("sso.example.com", "tok-retry")
        self.assertEqual(second, {"sub": "auth0|recovered", "email": "rec@acme.io"})

        # Network exception returns None safely
        async def boom_get(url: str, headers: dict | None = None):
            raise httpx.ConnectError("network down")

        auth._AUTH0_HTTP_CLIENTS[id(asyncio.get_running_loop())] = SimpleNamespace(is_closed=False, get=boom_get)  # type: ignore[assignment]
        self.assertIsNone(await auth._fetch_auth0_userinfo("sso.example.com", "tok-err"))

    async def test_fetch_auth0_userinfo_caps_ttl_to_jwt_expiry(self):
        calls = 0

        async def fake_get(_url: str, headers: dict | None = None):
            nonlocal calls
            calls += 1
            resp = MagicMock()
            resp.status_code = 200
            resp.json.return_value = {"sub": "auth0|ttl", "email": "ttl@acme.io", "email_verified": True}
            return resp

        auth._AUTH0_HTTP_CLIENTS[id(asyncio.get_running_loop())] = SimpleNamespace(is_closed=False, get=fake_get)  # type: ignore[assignment]

        # max_ttl_seconds <= 0 skips caching altogether
        res0 = await auth._fetch_auth0_userinfo("sso.example.com", "tok-exp", max_ttl_seconds=0.0)
        self.assertEqual(res0["email"], "ttl@acme.io")
        self.assertEqual(len(auth._USERINFO_CACHE), 0)

        # Positive max_ttl_seconds caps cache deadline relative to entry time, not post-fetch completion
        before = time.monotonic()
        res1 = await auth._fetch_auth0_userinfo("sso.example.com", "tok-short", max_ttl_seconds=12.0)
        self.assertEqual(res1["email"], "ttl@acme.io")
        self.assertEqual(len(auth._USERINFO_CACHE), 1)
        deadline = next(iter(auth._USERINFO_CACHE.values()))[0]
        self.assertLessEqual(deadline, before + 12.1)

        # If max_ttl_seconds elapses while waiting on fetch, result is returned without caching
        async def slow_get(_url: str, headers: dict | None = None):
            await asyncio.sleep(0.05)
            resp = MagicMock()
            resp.status_code = 200
            resp.json.return_value = {"sub": "auth0|slow", "email": "slow@acme.io", "email_verified": True}
            return resp

        auth._AUTH0_HTTP_CLIENTS[id(asyncio.get_running_loop())] = SimpleNamespace(is_closed=False, get=slow_get)  # type: ignore[assignment]
        auth._USERINFO_CACHE.clear()
        res_slow = await auth._fetch_auth0_userinfo("sso.example.com", "tok-slow-exp", max_ttl_seconds=0.01)
        self.assertEqual(res_slow["email"], "slow@acme.io")
        self.assertEqual(len(auth._USERINFO_CACHE), 0)
        self.assertEqual(calls, 2)


class RequireAuthParityTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        auth._USERINFO_CACHE.clear()
        auth._VERIFIED_JWT_CACHE.clear()
        auth._AUTH0_HTTP_CLIENTS.clear()

    def tearDown(self):
        auth._USERINFO_CACHE.clear()
        auth._VERIFIED_JWT_CACHE.clear()
        auth._AUTH0_HTTP_CLIENTS.clear()

    async def test_jwks_jwt_missing_email_enriches_verified_email_and_ignores_nickname(self):
        dep_calls = 0

        async def fake_dep(_req):
            nonlocal dep_calls
            dep_calls += 1
            return {
                "sub": "github|777",
                "iss": "https://sso.example.com/",
                "exp": int(time.time()) + 300,
            }

        # Case 1: /userinfo returns GitHub nickname without verified email -> remains keyed by sub only
        userinfo_nick_only = AsyncMock(return_value={"sub": "github|777", "nickname": "Octo_Dev"})
        req_nick = _make_request("jwt-github-nick-only", [(b"x-user-email", b"spoofed@evil.io")])

        with patch.object(auth, "_require_auth_dependency", fake_dep), \
             patch.object(auth, "_auth0_warmed", True), \
             patch.object(auth, "AUTH0_DOMAIN", "sso.example.com"), \
             patch.object(auth, "_fetch_auth0_userinfo", userinfo_nick_only):
            c1 = await auth.require_auth_if_configured(req_nick)
            c2 = await auth.require_auth_if_configured(req_nick)

        self.assertEqual(c1["sub"], "github|777")
        self.assertNotIn("email", c1)
        self.assertNotIn("email", c2)
        self.assertEqual(dep_calls, 1)
        self.assertEqual(userinfo_nick_only.await_count, 1)
        self.assertEqual(userinfo_nick_only.await_args.args, ("sso.example.com", "jwt-github-nick-only"))
        self.assertLessEqual(userinfo_nick_only.await_args.kwargs["max_ttl_seconds"], 300.0)

        # Case 2: /userinfo returns email_verified=True -> enriches verified email and caches
        auth._VERIFIED_JWT_CACHE.clear()
        dep_calls = 0
        userinfo_verified = AsyncMock(
            return_value={
                "sub": "github|777",
                "nickname": "Octo_Dev",
                "email": "Octo.Verified@Acme.IO",
                "email_verified": True,
            }
        )
        req_verified = _make_request("jwt-github-verified", [(b"x-user-email", b"spoofed@evil.io")])

        with patch.object(auth, "_require_auth_dependency", fake_dep), \
             patch.object(auth, "_auth0_warmed", True), \
             patch.object(auth, "AUTH0_DOMAIN", "sso.example.com"), \
             patch.object(auth, "_fetch_auth0_userinfo", userinfo_verified):
            v1 = await auth.require_auth_if_configured(req_verified)
            v2 = await auth.require_auth_if_configured(req_verified)

        self.assertEqual(v1["email"], "octo.verified@acme.io")
        self.assertEqual(v2["email"], "octo.verified@acme.io")
        self.assertEqual(dep_calls, 1)
        self.assertEqual(userinfo_verified.await_count, 1)

    async def test_jwks_jwt_skips_cache_when_userinfo_enrichment_fails_and_retries(self):
        dep_calls = 0

        async def fake_dep(_req):
            nonlocal dep_calls
            dep_calls += 1
            return {
                "sub": "google-oauth2|555",
                "iss": "https://sso.example.com/",
                "exp": int(time.time()) + 300,
            }

        userinfo_mock = AsyncMock(
            side_effect=[
                None,
                {"sub": "google-oauth2|555", "email": "alice@acme.io", "email_verified": True},
            ]
        )
        req = _make_request("jwt-transient-fail", [(b"x-user-email", b"spoofed@evil.io")])

        with patch.object(auth, "_require_auth_dependency", fake_dep), \
             patch.object(auth, "_auth0_warmed", True), \
             patch.object(auth, "AUTH0_DOMAIN", "sso.example.com"), \
             patch.object(auth, "_fetch_auth0_userinfo", userinfo_mock):
            # First call: /userinfo failed -> preserves sub, no email, NOT cached
            first = await auth.require_auth_if_configured(req)
            self.assertEqual(first["sub"], "google-oauth2|555")
            self.assertNotIn("email", first)
            self.assertEqual(len(auth._VERIFIED_JWT_CACHE), 0)

            # Second call: retries dep + /userinfo -> succeeds and caches enriched claims
            second = await auth.require_auth_if_configured(req)
            self.assertEqual(second["email"], "alice@acme.io")
            self.assertEqual(len(auth._VERIFIED_JWT_CACHE), 1)

            # Third call: hits JWT cache
            third = await auth.require_auth_if_configured(req)
            self.assertEqual(third["email"], "alice@acme.io")

        self.assertEqual(dep_calls, 2)
        self.assertEqual(userinfo_mock.await_count, 2)

    async def test_audience_less_bearer_rejected_and_unauthenticated_prod_401(self):
        userinfo_mock = AsyncMock(return_value={"sub": "auth0|123", "email": "user@acme.io", "email_verified": True})

        with patch.object(auth, "_require_auth_dependency", None), \
             patch.object(auth, "AUTH0_DOMAIN", "sso.example.com"), \
             patch.object(auth, "_fetch_auth0_userinfo", userinfo_mock), \
             patch.dict(os.environ, {"TESSERAK_ALLOW_DEV_HEADER_AUTH": "false"}):
            # Audience-less Bearer tokens are never accepted via /userinfo alone
            with self.assertRaises(HTTPException) as opaque_ctx:
                await auth.require_auth_if_configured(_make_request("opaque-tok-1"))
            self.assertEqual(opaque_ctx.exception.status_code, 401)
            self.assertEqual(opaque_ctx.exception.detail, "Authentication required. Please sign in to continue.")
            userinfo_mock.assert_not_awaited()

            # Missing token -> prod 401 without dev env var hint
            with self.assertRaises(HTTPException) as unauth_ctx:
                await auth.require_auth_if_configured(_make_request(None, [(b"x-user-email", b"victim@acme.io")]))
            self.assertEqual(unauth_ctx.exception.status_code, 401)
            self.assertEqual(unauth_ctx.exception.detail, "Authentication required. Please sign in to continue.")
            self.assertNotIn("TESSERAK_ALLOW_DEV_HEADER_AUTH", str(unauth_ctx.exception.detail))

        # Even if TESSERAK_ALLOW_DEV_HEADER_AUTH=true, an unverified Bearer token without JWKS audience still 401s
        with patch.object(auth, "_require_auth_dependency", None), \
             patch.object(auth, "AUTH0_DOMAIN", "sso.example.com"), \
             patch.object(auth, "_fetch_auth0_userinfo", userinfo_mock), \
             patch.dict(os.environ, {"TESSERAK_ALLOW_DEV_HEADER_AUTH": "true"}):
            with self.assertRaises(HTTPException) as bad_tok_ctx:
                await auth.require_auth_if_configured(_make_request("bad-tok-dev"))
            self.assertEqual(bad_tok_ctx.exception.status_code, 401)
            userinfo_mock.assert_not_awaited()

            # No token with dev header auth enabled returns {}
            self.assertEqual(await auth.require_auth_if_configured(_make_request(None)), {})


class ClusterAccessParityTests(unittest.IsolatedAsyncioTestCase):
    async def test_connector_identity_never_reads_header_when_dev_auth_disabled(self):
        # 1. Claims with sub only and X-User-Email set while dev header auth is disabled -> uses sub, ignores header
        req = _make_request("jwt-tok", [(b"x-user-email", b"victim@acme.io")])
        with patch.object(auth, "require_auth_if_configured", AsyncMock(return_value={"sub": "github|123", "exp": int(time.time()) + 300})), \
             patch.dict(os.environ, {"TESSERAK_ALLOW_DEV_HEADER_AUTH": "false"}):
            email, _, _ = await ca._connector_identity(req)
        self.assertEqual(email, "github|123")

        # 2. Empty claims + X-User-Email while dev header auth is disabled -> 401
        with patch.object(auth, "require_auth_if_configured", AsyncMock(return_value={})), \
             patch.dict(os.environ, {"TESSERAK_ALLOW_DEV_HEADER_AUTH": "false"}):
            with self.assertRaises(HTTPException) as ctx:
                await ca._connector_identity(req)
            self.assertEqual(ctx.exception.status_code, 401)

        # 3. Empty claims + X-User-Email while dev header auth is enabled -> uses header
        with patch.object(auth, "require_auth_if_configured", AsyncMock(return_value={})), \
             patch.dict(os.environ, {"TESSERAK_ALLOW_DEV_HEADER_AUTH": "true"}):
            email_dev, _, _ = await ca._connector_identity(req)
        self.assertEqual(email_dev, "victim@acme.io")

    async def test_connector_identity_invokes_reconcile_and_handles_db_errors_gracefully(self):
        req = _make_request("jwt-tok")
        claims = {"sub": "github|999", "email": "Octo@Acme.IO", "exp": int(time.time()) + 300}
        reconcile_mock = MagicMock(return_value=True)
        fake_db = object()

        with patch.object(auth, "require_auth_if_configured", AsyncMock(return_value=claims)), \
             patch.object(ca, "get_db", return_value=fake_db), \
             patch.object(org_context, "reconcile_legacy_sub_identity", reconcile_mock, create=True):
            email, _, _ = await ca._connector_identity(req)

        self.assertEqual(email, "octo@acme.io")
        reconcile_mock.assert_called_once_with(fake_db, "github|999", "octo@acme.io")

        # RuntimeError from get_db() (e.g., DB-less unit test) is caught and logged, identity still resolves
        with patch.object(auth, "require_auth_if_configured", AsyncMock(return_value=claims)), \
             patch.object(ca, "get_db", side_effect=RuntimeError("no DATABASE_URL")), \
             patch.object(org_context, "reconcile_legacy_sub_identity", reconcile_mock, create=True):
            email2, _, _ = await ca._connector_identity(req)
        self.assertEqual(email2, "octo@acme.io")

        # SQLAlchemyError from reconcile_legacy_sub_identity is caught and logged, identity still resolves
        with patch.object(auth, "require_auth_if_configured", AsyncMock(return_value=claims)), \
             patch.object(ca, "get_db", return_value=fake_db), \
             patch.object(
                 org_context,
                 "reconcile_legacy_sub_identity",
                 MagicMock(side_effect=SQLAlchemyError("db offline")),
                 create=True,
             ):
            email3, _, _ = await ca._connector_identity(req)
        self.assertEqual(email3, "octo@acme.io")

    async def test_connector_identity_persists_and_resolves_subject_link(self):
        org_context.clear_reconciled_sub_cache()
        self.addCleanup(org_context.clear_reconciled_sub_cache)

        with tempfile.TemporaryDirectory() as tmp:
            db = DatabaseManager(f"sqlite:///{tmp}/connector_link.db")
            db.init_schema()
            try:
                req = _make_request("jwt-tok")
                with patch.object(ca, "get_db", return_value=db):
                    # First call has verified email + sub -> persists link
                    with patch.object(
                        auth,
                        "require_auth_if_configured",
                        AsyncMock(
                            return_value={
                                "sub": "google-oauth2|321",
                                "email": "Linked@Acme.IO",
                                "iss": "https://sso.example.com/",
                                "exp": int(time.time()) + 300,
                            }
                        ),
                    ):
                        email1, _, _ = await ca._connector_identity(req)
                    self.assertEqual(email1, "linked@acme.io")

                    # Subsequent call with sub only (e.g., transient /userinfo failure) resolves via link
                    with patch.object(
                        auth,
                        "require_auth_if_configured",
                        AsyncMock(
                            return_value={
                                "sub": "google-oauth2|321",
                                "iss": "https://sso.example.com/",
                                "exp": int(time.time()) + 300,
                            }
                        ),
                    ):
                        email2, _, _ = await ca._connector_identity(req)
                    self.assertEqual(email2, "linked@acme.io")

                    # Clear memory cache and verify DB persistence resolves it
                    org_context.clear_reconciled_sub_cache()
                    with patch.object(
                        auth,
                        "require_auth_if_configured",
                        AsyncMock(
                            return_value={
                                "sub": "google-oauth2|321",
                                "iss": "https://sso.example.com/",
                                "exp": int(time.time()) + 300,
                            }
                        ),
                    ):
                        email3, _, _ = await ca._connector_identity(req)
                    self.assertEqual(email3, "linked@acme.io")

                    # Verify lookup_linked_email_for_subject and record_verified_subject_link serialize per subject
                    import threading
                    org_context.clear_reconciled_sub_cache()
                    lookup_in_db = threading.Event()
                    orig_session_scope = db.session_scope

                    def slow_lookup_scope():
                        cm = orig_session_scope()
                        if threading.current_thread().name == "slow-lookup":
                            lookup_in_db.set()
                            time.sleep(0.05)
                        return cm

                    results: list[str | None] = []

                    def run_lookup():
                        results.append(org_context.lookup_linked_email_for_subject(db, "google-oauth2|321"))

                    def run_update():
                        lookup_in_db.wait(timeout=2.0)
                        org_context.record_verified_subject_link(
                            db, "google-oauth2|321", "newer@acme.io", "https://sso.example.com/"
                        )

                    with patch.object(db, "session_scope", side_effect=slow_lookup_scope):
                        t_lookup = threading.Thread(target=run_lookup, name="slow-lookup")
                        t_update = threading.Thread(target=run_update, name="fast-update")
                        t_lookup.start()
                        t_update.start()
                        t_lookup.join(timeout=3.0)
                        t_update.join(timeout=3.0)

                    self.assertEqual(results, ["linked@acme.io"])
                    self.assertEqual(
                        org_context.lookup_linked_email_for_subject(db, "google-oauth2|321"),
                        "newer@acme.io",
                    )

                    # Stale observation with older verified_at cannot overwrite newer verified link
                    org_context.record_verified_subject_link(
                        db,
                        "google-oauth2|freshness",
                        "newer@acme.io",
                        "https://sso.example.com/",
                        verified_at=2000.0,
                    )
                    org_context.record_verified_subject_link(
                        db,
                        "google-oauth2|freshness",
                        "stale-old@acme.io",
                        "https://sso.example.com/",
                        verified_at=1500.0,
                    )
                    org_context.clear_reconciled_sub_cache()
                    self.assertEqual(
                        org_context.lookup_linked_email_for_subject(db, "google-oauth2|freshness"),
                        "newer@acme.io",
                    )
                    # Genuinely newer verified_at DOES replace the stored link
                    org_context.record_verified_subject_link(
                        db,
                        "google-oauth2|freshness",
                        "latest@acme.io",
                        "https://sso.example.com/",
                        verified_at=3000.0,
                    )
                    self.assertEqual(
                        org_context.lookup_linked_email_for_subject(db, "google-oauth2|freshness"),
                        "latest@acme.io",
                    )

                    # Advancing timestamp on unchanged email prevents an intermediate delayed observation from winning
                    org_context.record_verified_subject_link(
                        db,
                        "google-oauth2|freshness",
                        "latest@acme.io",
                        "https://sso.example.com/",
                        verified_at=5000.0,
                    )
                    org_context.record_verified_subject_link(
                        db,
                        "google-oauth2|freshness",
                        "delayed@acme.io",
                        "https://sso.example.com/",
                        verified_at=4000.0,
                    )
                    org_context.clear_reconciled_sub_cache()
                    self.assertEqual(
                        org_context.lookup_linked_email_for_subject(db, "google-oauth2|freshness"),
                        "latest@acme.io",
                    )
            finally:
                db.engine.dispose()

    async def test_verified_principal_uses_get_configured_auth0_domain(self):
        req = _make_request("jwt-tok")
        with patch.object(auth, "AUTH0_DOMAIN", auth._INITIAL_AUTH0_DOMAIN), \
             patch.object(ca.auth, "auth0_verifier", object()), \
             patch.dict(os.environ, {"AUTH0_DOMAIN": "", "TESSERAK_AUTH0_DOMAIN": "https://tesserak.us.auth0.com/"}), \
             patch.object(
                 auth,
                 "require_auth_if_configured",
                 AsyncMock(return_value={"iss": "https://tesserak.us.auth0.com/", "sub": "auth0|op", "exp": int(time.time()) + 300}),
             ):
            principal = await ca._verified_principal(req)
        self.assertEqual(principal.issuer, "https://tesserak.us.auth0.com/")
        self.assertEqual(principal.principal_id, "auth0|op")


class EndToEndAuthWorkspaceParityTests(unittest.TestCase):
    def setUp(self):
        auth._USERINFO_CACHE.clear()
        auth._USERINFO_FETCH_LOCKS.clear()
        auth._VERIFIED_JWT_CACHE.clear()
        auth._AUTH0_HTTP_CLIENTS.clear()
        org_context.clear_reconciled_sub_cache()
        connections._ACCOUNT_CONN_CACHE.clear()
        resources_service.invalidate_resource_cache()

    def tearDown(self):
        auth._USERINFO_CACHE.clear()
        auth._USERINFO_FETCH_LOCKS.clear()
        auth._VERIFIED_JWT_CACHE.clear()
        auth._AUTH0_HTTP_CLIENTS.clear()
        org_context.clear_reconciled_sub_cache()
        connections._ACCOUNT_CONN_CACHE.clear()
        resources_service.invalidate_resource_cache()

    def _build_client(self) -> TestClient:
        app = FastAPI()
        app.include_router(tesserak_router.public_router)
        app.include_router(tesserak_router.router)
        app.include_router(org_context.router)
        app.include_router(rbac_policy.router)
        return TestClient(app)

    def test_rs256_missing_email_enrichment_reconciles_github_sub_and_isolates_personal_invites(self):
        with tempfile.TemporaryDirectory() as tmp:
            db = DatabaseManager(f"sqlite:///{tmp}/e2e_rs256.db")
            db.init_schema()
            sub_gh = "github|86420"
            sub_prefix = _slugify_org_label(sub_gh)[:40]

            with db.session_scope() as session:
                session.add(
                    OrganizationRecord(
                        id="org-gh-86420",
                        slug=f"{sub_prefix}-1a2b3c",
                        name="Personal Workspace",
                        account_type="personal",
                        dek_enc=db.generate_wrapped_dek(),
                        created_by=sub_gh,
                    )
                )
                session.flush()
                session.add(
                    OrgMembershipRecord(
                        org_id="org-gh-86420",
                        user_email=sub_gh,
                        base_role="owner",
                        invited_by=sub_gh,
                    )
                )

            with db.session_scope() as session:
                session.add(
                    AwsConnectionRecord(
                        id="conn-gh-e2e",
                        org_id="org-gh-86420",
                        user_email=sub_gh,
                        account_name="GH Sandbox",
                        access_key="AKIAGHE2E",
                        secret_key_enc=db.encrypt_org_str("org-gh-86420", "secret-gh-e2e"),
                        region="us-east-1",
                        type="aws",
                        status="connected",
                        created_at="2026-01-01T00:00:00Z",
                        last_updated="2026-01-01T00:00:00Z",
                    )
                )

            userinfo_requests: list[str] = []
            userinfo_fail_transient = False

            def _transport_handler(request: httpx.Request) -> httpx.Response:
                userinfo_requests.append(str(request.url))
                if userinfo_fail_transient:
                    return httpx.Response(503, json={"error": "temporarily_unavailable"})
                if (
                    str(request.url) == "https://sso.tesserak.example/userinfo"
                    and request.headers.get("Authorization") == "Bearer rs256-jwt-no-email"
                ):
                    return httpx.Response(
                        200,
                        json={
                            "sub": sub_gh,
                            "email": "Octo.Builder@Acme.IO",
                            "email_verified": True,
                            "nickname": "Octo_Builder",
                        },
                    )
                return httpx.Response(401, json={"error": "invalid_token"})

            real_async_client = httpx.AsyncClient

            def _mock_async_client(*args, **kwargs):
                return real_async_client(transport=httpx.MockTransport(_transport_handler))

            async def fake_rs256_dep(_req):
                return {
                    "sub": sub_gh,
                    "iss": "https://sso.tesserak.example/",
                    "exp": int(time.time()) + 300,
                }

            client = self._build_client()
            with patch.object(org_context, "get_db", return_value=db), \
                 patch.object(rbac_policy, "get_db", return_value=db), \
                 patch.object(tesserak_router, "get_db", return_value=db), \
                 patch.object(auth, "AUTH0_DOMAIN", auth._INITIAL_AUTH0_DOMAIN), \
                 patch.object(auth, "AUTH0_AUDIENCE", auth._INITIAL_AUTH0_AUDIENCE), \
                 patch.object(auth, "_require_auth_dependency", fake_rs256_dep), \
                 patch.object(auth, "_auth0_warmed", True), \
                 patch.object(auth.httpx, "AsyncClient", side_effect=_mock_async_client), \
                 patch.dict(
                     os.environ,
                     {
                         "AUTH0_DOMAIN": "",
                         "AUTH0_AUDIENCE": "",
                         "TESSERAK_AUTH0_DOMAIN": "https://sso.tesserak.example/",
                         "TESSERAK_AUTH0_AUDIENCE": "https://api.tesserak.local",
                         "TESSERAK_ALLOW_DEV_HEADER_AUTH": "false",
                     },
                 ):
                # Status endpoint reflects active Auth0 JWT mode
                status_res = client.get("/api/auth/status")
                self.assertEqual(status_res.status_code, 200)
                self.assertEqual(status_res.json()["mode"], "auth0")
                self.assertTrue(status_res.json()["audienceConfigured"])
                self.assertFalse(status_res.json()["devHeaderAuthEnabled"])

                # Spoofed X-User-Email is ignored; RS256 claims enriched via /userinfo and reconciled
                headers = {
                    "Authorization": "Bearer rs256-jwt-no-email",
                    "X-User-Email": "spoofed@evil.io",
                }
                orgs_res = client.get("/api/orgs", headers=headers)
                self.assertEqual(orgs_res.status_code, 200)
                orgs_payload = orgs_res.json()
                self.assertEqual(orgs_payload["activeOrgId"], "org-gh-86420")
                self.assertEqual(len(orgs_payload["orgs"]), 1)
                self.assertTrue(orgs_payload["orgs"][0]["isPersonal"])
                self.assertTrue(orgs_payload["orgs"][0]["slug"].startswith("octo-builder-personal"))
                self.assertEqual(userinfo_requests, ["https://sso.tesserak.example/userinfo"])

                # Transient /userinfo outage with uncached token and cold subject cache still resolves via persisted user_identity_links
                auth._USERINFO_CACHE.clear()
                auth._VERIFIED_JWT_CACHE.clear()
                org_context.clear_reconciled_sub_cache()
                userinfo_fail_transient = True
                orgs_transient = client.get(
                    "/api/orgs",
                    headers={"Authorization": "Bearer rs256-jwt-transient-outage"},
                )
                self.assertEqual(orgs_transient.status_code, 200)
                self.assertEqual(orgs_transient.json()["activeOrgId"], "org-gh-86420")
                self.assertEqual(len(orgs_transient.json()["orgs"]), 1)
                userinfo_fail_transient = False

                # Personal workspace blocks teammate invites with 400
                inv_personal = client.post(
                    "/api/orgs/org-gh-86420/invites",
                    headers=headers,
                    json={"email": "teammate@acme.io", "baseRole": "viewer"},
                )
                self.assertEqual(inv_personal.status_code, 400)
                self.assertEqual(
                    inv_personal.json()["detail"],
                    "Personal workspaces are private to a single owner. Create an Organization workspace to invite teammates.",
                )

                # Creating an organization workspace unlocks 201 invites
                team_res = client.post(
                    "/api/orgs",
                    headers=headers,
                    json={"name": "Octo Team", "accountType": "organization"},
                )
                self.assertEqual(team_res.status_code, 201)
                team_org_id = team_res.json()["id"]

                inv_team = client.post(
                    f"/api/orgs/{team_org_id}/invites",
                    headers=headers,
                    json={"email": "teammate@acme.io", "baseRole": "operator"},
                )
                self.assertEqual(inv_team.status_code, 201)
                self.assertEqual(inv_team.json()["invite"]["email"], "teammate@acme.io")
                self.assertEqual(
                    inv_team.json()["invite"]["invitedBy"],
                    "octo.builder@acme.io",
                )

            with db.session_scope() as session:
                conn_row = session.get(AwsConnectionRecord, "conn-gh-e2e")
                self.assertEqual(conn_row.user_email, "octo.builder@acme.io")
                self.assertEqual(db.decrypt_org_str("org-gh-86420", conn_row.secret_key_enc), "secret-gh-e2e")
                link_row = session.get(UserIdentityLinkRecord, sub_gh)
                self.assertIsNotNone(link_row)
                self.assertEqual(link_row.user_email, "octo.builder@acme.io")
                self.assertEqual(link_row.issuer, "https://sso.tesserak.example/")

            db.engine.dispose()

    def test_rs256_case_b_merge_and_audienceless_fail_closed(self):
        with tempfile.TemporaryDirectory() as tmp:
            db = DatabaseManager(f"sqlite:///{tmp}/e2e_case_b.db")
            db.init_schema()
            sub_google = "google-oauth2|556677"
            clean_email = "alice@acme.io"

            with db.session_scope() as session:
                session.add_all([
                    OrganizationRecord(
                        id="org-ggl-src",
                        slug="google-oauth2-556677",
                        name="Personal Workspace",
                        account_type="personal",
                        dek_enc=db.generate_wrapped_dek(),
                        created_by=sub_google,
                    ),
                    OrganizationRecord(
                        id="org-alice-dst",
                        slug="alice-personal",
                        name="Personal Workspace",
                        account_type="personal",
                        dek_enc=db.generate_wrapped_dek(),
                        created_by=clean_email,
                    ),
                ])
                session.flush()
                session.add_all([
                    OrgMembershipRecord(
                        org_id="org-ggl-src",
                        user_email=sub_google,
                        base_role="owner",
                        invited_by=sub_google,
                    ),
                    OrgMembershipRecord(
                        org_id="org-alice-dst",
                        user_email=clean_email,
                        base_role="owner",
                        invited_by=clean_email,
                    ),
                ])

            with db.session_scope() as session:
                session.add(
                    AwsConnectionRecord(
                        id="conn-ggl-merge",
                        org_id="org-ggl-src",
                        user_email=sub_google,
                        account_name="Legacy GGL AWS",
                        access_key="AKIAGGLM",
                        secret_key_enc=db.encrypt_org_str("org-ggl-src", "ggl-merge-secret"),
                        region="us-west-2",
                        type="aws",
                        status="connected",
                        created_at="2026-01-01T00:00:00Z",
                        last_updated="2026-01-01T00:00:00Z",
                    )
                )

            def _transport_handler(request: httpx.Request) -> httpx.Response:
                if (
                    str(request.url) == "https://sso.tesserak.example/userinfo"
                    and request.headers.get("Authorization") == "Bearer rs256-ggl-token"
                ):
                    return httpx.Response(
                        200,
                        json={"sub": sub_google, "email": "Alice@Acme.IO", "email_verified": True},
                    )
                return httpx.Response(401, json={"error": "invalid_token"})

            real_async_client = httpx.AsyncClient

            def _mock_async_client(*args, **kwargs):
                return real_async_client(transport=httpx.MockTransport(_transport_handler))

            async def fake_rs256_ggl_dep(_req):
                return {
                    "sub": sub_google,
                    "iss": "https://sso.tesserak.example/",
                    "exp": int(time.time()) + 300,
                }

            client = self._build_client()
            # 1. Without AUTH0_AUDIENCE / verifier, Bearer tokens fail closed with 401
            with patch.object(org_context, "get_db", return_value=db), \
                 patch.object(rbac_policy, "get_db", return_value=db), \
                 patch.object(tesserak_router, "get_db", return_value=db), \
                 patch.object(auth, "AUTH0_DOMAIN", auth._INITIAL_AUTH0_DOMAIN), \
                 patch.object(auth, "AUTH0_AUDIENCE", auth._INITIAL_AUTH0_AUDIENCE), \
                 patch.object(auth, "_require_auth_dependency", None), \
                 patch.dict(
                     os.environ,
                     {
                         "AUTH0_DOMAIN": "",
                         "AUTH0_AUDIENCE": "",
                         "TESSERAK_AUTH0_DOMAIN": "https://sso.tesserak.example/",
                         "TESSERAK_AUTH0_AUDIENCE": "",
                         "TESSERAK_ALLOW_DEV_HEADER_AUTH": "false",
                     },
                 ):
                unauth_res = client.get("/api/orgs", headers={"X-User-Email": "alice@acme.io"})
                self.assertEqual(unauth_res.status_code, 401)
                self.assertEqual(
                    unauth_res.json()["detail"],
                    "Authentication required. Please sign in to continue.",
                )

                no_aud_res = client.get("/api/orgs", headers={"Authorization": "Bearer rs256-ggl-token"})
                self.assertEqual(no_aud_res.status_code, 401)

            # 2. With RS256 JWKS verifier + /userinfo verified email, Case B personal org merge runs cleanly
            with patch.object(org_context, "get_db", return_value=db), \
                 patch.object(rbac_policy, "get_db", return_value=db), \
                 patch.object(tesserak_router, "get_db", return_value=db), \
                 patch.object(auth, "AUTH0_DOMAIN", auth._INITIAL_AUTH0_DOMAIN), \
                 patch.object(auth, "AUTH0_AUDIENCE", auth._INITIAL_AUTH0_AUDIENCE), \
                 patch.object(auth, "_require_auth_dependency", fake_rs256_ggl_dep), \
                 patch.object(auth, "_auth0_warmed", True), \
                 patch.object(auth.httpx, "AsyncClient", side_effect=_mock_async_client), \
                 patch.dict(
                     os.environ,
                     {
                         "AUTH0_DOMAIN": "",
                         "AUTH0_AUDIENCE": "",
                         "TESSERAK_AUTH0_DOMAIN": "https://sso.tesserak.example/",
                         "TESSERAK_AUTH0_AUDIENCE": "https://api.tesserak.local",
                         "TESSERAK_ALLOW_DEV_HEADER_AUTH": "false",
                     },
                 ):
                headers = {
                    "Authorization": "Bearer rs256-ggl-token",
                    "X-User-Email": "spoofed@evil.io",
                }
                orgs_res = client.get("/api/orgs", headers=headers)
                self.assertEqual(orgs_res.status_code, 200)
                orgs_payload = orgs_res.json()
                self.assertEqual(orgs_payload["activeOrgId"], "org-alice-dst")
                self.assertEqual([o["id"] for o in orgs_payload["orgs"]], ["org-alice-dst"])

                inv_personal = client.post(
                    "/api/orgs/org-alice-dst/invites",
                    headers=headers,
                    json={"email": "bob@acme.io", "baseRole": "viewer"},
                )
                self.assertEqual(inv_personal.status_code, 400)

            with db.session_scope() as session:
                self.assertIsNone(session.get(OrganizationRecord, "org-ggl-src"))
                conn_row = session.get(AwsConnectionRecord, "conn-ggl-merge")
                self.assertEqual(conn_row.org_id, "org-alice-dst")
                self.assertEqual(conn_row.user_email, clean_email)
                self.assertEqual(db.decrypt_org_str("org-alice-dst", conn_row.secret_key_enc), "ggl-merge-secret")
                link_row = session.get(UserIdentityLinkRecord, sub_google)
                self.assertIsNotNone(link_row)
                self.assertEqual(link_row.user_email, clean_email)

            db.engine.dispose()


if __name__ == "__main__":
    unittest.main()
