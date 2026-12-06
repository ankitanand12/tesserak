from collections import OrderedDict
from typing import Any, Dict, List, Optional, Tuple
from pydantic import BaseModel
from datetime import datetime
import asyncio
import hashlib
import os
import threading
import boto3
from botocore.config import Config
import time
import uuid

from db import AwsConnectionRecord, DatabaseManager, get_db, normalize_email

STS_BOTO_CONFIG = Config(connect_timeout=4, read_timeout=6, retries={"max_attempts": 1})
AWS_CLIENT_CONFIG = Config(connect_timeout=5, read_timeout=15, retries={"max_attempts": 1})
STS_CACHE_TTL_SECONDS = 60.0

_ACCOUNT_CONN_CACHE_TTL_SECONDS = 30.0
_ACCOUNT_CONN_CACHE_MAX_ENTRIES = 1024
_ACCOUNT_CONN_CACHE: "OrderedDict[tuple[int, str, str], tuple[float, Connection]]" = OrderedDict()

_POOL_LOCK = threading.Lock()
_POOL_EPOCH = 0
_LAST_BOTO3_CLIENT = boto3.client
_BOTO_POOL_LOCAL = threading.local()
_BOTO_POOL_MAX_PER_THREAD = 16


def _secret_digest(secret_key: str) -> str:
    return hashlib.sha256((secret_key or "").encode("utf-8")).hexdigest()[:16]


def _current_pool_epoch() -> int:
    with _POOL_LOCK:
        return _POOL_EPOCH


def _bump_pool_epoch() -> int:
    global _POOL_EPOCH
    with _POOL_LOCK:
        _POOL_EPOCH += 1
        return _POOL_EPOCH


def _clear_boto_pool_for_tests() -> None:
    global _LAST_BOTO3_CLIENT, _POOL_EPOCH
    with _POOL_LOCK:
        _LAST_BOTO3_CLIENT = boto3.client
        _POOL_EPOCH += 1
    pool = getattr(_BOTO_POOL_LOCAL, "clients", None)
    if isinstance(pool, OrderedDict):
        pool.clear()


def _invalidate_account_conn_cache(
    engine_id: int,
    *,
    user_email: Optional[str] = None,
    org_id: Optional[str] = None,
    access_key: Optional[str] = None,
) -> None:
    norm_email = normalize_email(user_email) if user_email else None
    clean_org = org_id.strip() if org_id else None
    targets = {t for t in (norm_email, clean_org) if t is not None}
    with _POOL_LOCK:
        keys_to_drop = []
        for k, (_, conn) in _ACCOUNT_CONN_CACHE.items():
            if k[0] != engine_id:
                continue
            if targets and k[1] not in targets:
                continue
            if access_key is not None and conn.accessKey != access_key:
                continue
            keys_to_drop.append(k)
        for k in keys_to_drop:
            _ACCOUNT_CONN_CACHE.pop(k, None)


def get_boto_client(
    service: str,
    *,
    access_key: str,
    secret_key: str,
    region: Optional[str] = None,
    config: Optional[Config] = None,
) -> Any:
    """Return a thread-local pooled boto3 client keyed by credentials digest, region, service, and epoch."""
    global _LAST_BOTO3_CLIENT, _POOL_EPOCH
    clean_region = region or "us-east-1"
    with _POOL_LOCK:
        if boto3.client is not _LAST_BOTO3_CLIENT:
            _LAST_BOTO3_CLIENT = boto3.client
            _POOL_EPOCH += 1
        epoch = _POOL_EPOCH
    key = (access_key, _secret_digest(secret_key), clean_region, service, epoch)
    pool = getattr(_BOTO_POOL_LOCAL, "clients", None)
    if not isinstance(pool, OrderedDict):
        pool = OrderedDict()
        _BOTO_POOL_LOCAL.clients = pool

    client = pool.get(key)
    if client is not None:
        pool.move_to_end(key)
        return client

    client = boto3.client(
        service,
        aws_access_key_id=access_key,
        aws_secret_access_key=secret_key,
        region_name=clean_region,
        config=config or AWS_CLIENT_CONFIG,
    )
    pool[key] = client
    pool.move_to_end(key)
    while len(pool) > _BOTO_POOL_MAX_PER_THREAD:
        _, evicted = pool.popitem(last=False)
        try:
            evicted.close()
        except Exception:
            pass
    return client

class ConnectionBase(BaseModel):
    accessKey: str
    secretKey: str
    region: Optional[str] = None
    accountName: str
    type: str = "aws"

class Connection(ConnectionBase):
    id: str
    status: str
    createdAt: str
    createdBy: str
    lastUpdated: str

class ConnectionManager:
    def __init__(self, storage_path: str = "connections", db: Optional[DatabaseManager] = None):
        self.storage_path = storage_path
        self.db = db or get_db()
        self._sts_cache: Dict[Tuple[str, str, str], Tuple[float, bool, str, Optional[str]]] = {}
        self._create_lock = asyncio.Lock()

    def _row_to_connection(self, row: AwsConnectionRecord, org_id: Optional[str] = None) -> Connection:
        effective_org_id = org_id or getattr(row, "org_id", None)
        return Connection(
            id=row.id,
            accessKey=row.access_key,
            secretKey=self.db.decrypt_org_str(effective_org_id, row.secret_key_enc),
            region=row.region,
            accountName=row.account_name,
            type=row.type,
            status=row.status,
            createdAt=row.created_at,
            createdBy=row.user_email,
            lastUpdated=row.last_updated,
        )

    def invalidate_cache(self, access_key: Optional[str] = None) -> None:
        _bump_pool_epoch()
        _invalidate_account_conn_cache(id(self.db.engine), access_key=access_key)
        if not access_key:
            self._sts_cache.clear()
            return
        keys_to_drop = [k for k in self._sts_cache if k[0] == access_key]
        for k in keys_to_drop:
            self._sts_cache.pop(k, None)

    @staticmethod
    def _test_sts_sync(access_key: str, secret_key: str, region: Optional[str]) -> str:
        client = get_boto_client(
            'sts',
            access_key=access_key,
            secret_key=secret_key,
            region=region or 'us-east-1',
            config=STS_BOTO_CONFIG,
        )
        identity = client.get_caller_identity()
        return identity['Account']

    async def test_connection(
        self,
        connection: ConnectionBase,
        use_cache: bool = False,
    ) -> tuple[bool, str, Optional[str]]:
        cache_key = (
            connection.accessKey,
            _secret_digest(connection.secretKey),
            connection.region or 'us-east-1',
        )
        now_mono = time.monotonic()
        if use_cache:
            cached = self._sts_cache.get(cache_key)
            if cached and cached[0] > now_mono:
                return cached[1], cached[2], cached[3]

        try:
            account_id = await asyncio.to_thread(
                self._test_sts_sync,
                connection.accessKey,
                connection.secretKey,
                connection.region,
            )
            result = (True, "Connection successful", account_id)
            self._sts_cache[cache_key] = (time.monotonic() + STS_CACHE_TTL_SECONDS, *result)
            return result
        except Exception as e:
            error_message = str(e)
            if "InvalidClientTokenId" in error_message:
                result = (False, "Invalid AWS Access Key ID", None)
                if use_cache:
                    self._sts_cache[cache_key] = (time.monotonic() + 10.0, *result)
            elif "SignatureDoesNotMatch" in error_message:
                result = (False, "Invalid AWS Secret Access Key", None)
                if use_cache:
                    self._sts_cache[cache_key] = (time.monotonic() + 10.0, *result)
            elif "InvalidAccessKeyId" in error_message:
                result = (False, "Invalid AWS Access Key ID", None)
                if use_cache:
                    self._sts_cache[cache_key] = (time.monotonic() + 10.0, *result)
            else:
                print(f"Connection test failed: {error_message}")
                result = (False, f"Connection failed: {error_message}", None)
            return result

    def _upsert_connection_sync(
        self,
        connection: ConnectionBase,
        user_email: str,
        now: str,
        org_id: Optional[str] = None,
    ) -> Connection:
        normalized_email = normalize_email(user_email)
        normalized_key = connection.accessKey.strip()
        clean_org = org_id.strip() if org_id else None
        secret_enc = (
            self.db.encrypt_org_str(clean_org, connection.secretKey)
            if clean_org
            else self.db.encrypt_str(connection.secretKey)
        )

        with self.db.session_scope() as session:
            query = session.query(AwsConnectionRecord)
            if clean_org is not None:
                existing = (
                    query.filter(
                        AwsConnectionRecord.org_id == clean_org,
                        AwsConnectionRecord.type == connection.type,
                        AwsConnectionRecord.access_key == normalized_key,
                    ).first()
                )
            else:
                existing = (
                    query.filter(
                        AwsConnectionRecord.user_email == normalized_email,
                        AwsConnectionRecord.type == connection.type,
                        AwsConnectionRecord.access_key == normalized_key,
                    ).first()
                )
            if existing:
                existing.account_name = connection.accountName
                existing.secret_key_enc = secret_enc
                existing.region = connection.region
                existing.status = "connected"
                existing.last_updated = now
                if clean_org is not None and not existing.org_id:
                    existing.org_id = clean_org
                row = existing
            else:
                connection_id = f"{connection.type}_{datetime.utcnow().strftime('%Y%m%d%H%M%S')}_{uuid.uuid4().hex[:6]}"
                row = AwsConnectionRecord(
                    id=connection_id,
                    org_id=clean_org,
                    user_email=normalized_email,
                    account_name=connection.accountName,
                    access_key=normalized_key,
                    secret_key_enc=secret_enc,
                    region=connection.region,
                    type=connection.type,
                    status="connected",
                    created_at=now,
                    last_updated=now,
                )
                session.add(row)
            session.flush()
            result = self._row_to_connection(row, org_id=clean_org)
        self.invalidate_cache(normalized_key)
        _invalidate_account_conn_cache(id(self.db.engine), user_email=normalized_email, org_id=clean_org)
        return result

    def _list_connections_sync(
        self,
        user_email: Optional[str] = None,
        org_id: Optional[str] = None,
    ) -> List[Connection]:
        clean_org = org_id.strip() if org_id else None
        with self.db.session_scope() as session:
            query = session.query(AwsConnectionRecord)
            if clean_org is not None:
                query = query.filter(AwsConnectionRecord.org_id == clean_org)
            elif user_email is not None:
                query = query.filter(AwsConnectionRecord.user_email == normalize_email(user_email))
            rows = query.order_by(AwsConnectionRecord.created_at.desc()).all()
            return [self._row_to_connection(r, org_id=clean_org) for r in rows]

    def _delete_connection_sync(self, connection_id: str, org_id: Optional[str] = None) -> bool:
        row_key: Optional[str] = None
        row_email: Optional[str] = None
        row_org_id: Optional[str] = None
        clean_org = org_id.strip() if org_id else None
        with self.db.session_scope() as session:
            if clean_org is not None:
                row = (
                    session.query(AwsConnectionRecord)
                    .filter(
                        AwsConnectionRecord.id == connection_id,
                        AwsConnectionRecord.org_id == clean_org,
                    )
                    .first()
                )
            else:
                row = session.get(AwsConnectionRecord, connection_id)
            if not row:
                return False
            row_key = row.access_key
            row_email = row.user_email
            row_org_id = row.org_id
            session.delete(row)
        self.invalidate_cache(row_key)
        _invalidate_account_conn_cache(id(self.db.engine), user_email=row_email, org_id=row_org_id)
        return True

    def _get_connection_sync(
        self,
        connection_id: str,
        org_id: Optional[str] = None,
    ) -> Optional[Connection]:
        clean_org = org_id.strip() if org_id else None
        with self.db.session_scope() as session:
            if clean_org is not None:
                row = (
                    session.query(AwsConnectionRecord)
                    .filter(
                        AwsConnectionRecord.id == connection_id,
                        AwsConnectionRecord.org_id == clean_org,
                    )
                    .first()
                )
            else:
                row = session.get(AwsConnectionRecord, connection_id)
            return self._row_to_connection(row, org_id=clean_org) if row else None

    async def create_connection(
        self,
        connection: ConnectionBase,
        user_email: str,
        org_id: Optional[str] = None,
    ) -> Connection:
        # Test the connection first without blocking the event loop
        is_valid, message, _ = await self.test_connection(connection, use_cache=False)
        if not is_valid:
            raise ValueError(message)

        now = datetime.utcnow().isoformat()
        async with self._create_lock:
            return await asyncio.to_thread(self._upsert_connection_sync, connection, user_email, now, org_id)

    async def list_connections(
        self,
        user_email: Optional[str] = None,
        org_id: Optional[str] = None,
    ) -> List[Connection]:
        return await asyncio.to_thread(self._list_connections_sync, user_email, org_id)

    async def delete_connection(
        self,
        connection_id: str,
        org_id: Optional[str] = None,
    ) -> bool:
        return await asyncio.to_thread(self._delete_connection_sync, connection_id, org_id)

    async def get_connection(
        self,
        connection_id: str,
        org_id: Optional[str] = None,
    ) -> Optional[Connection]:
        return await asyncio.to_thread(self._get_connection_sync, connection_id, org_id)

    async def get_valid_connection(
        self,
        user_email: str,
        org_id: Optional[str] = None,
    ) -> Optional[Connection]:
        """Get the newest valid AWS connection for the user or organization."""
        connections = (
            await self.list_connections(user_email, org_id=org_id)
            if org_id is not None
            else await self.list_connections(user_email)
        )
        sorted_conns = sorted(
            connections,
            key=lambda x: x.lastUpdated or x.createdAt or "",
            reverse=True,
        )
        for conn in sorted_conns:
            is_valid, _, _ = await self.test_connection(conn, use_cache=True)
            if is_valid:
                return conn
        return None

    async def get_connection_for_account(
        self,
        user_email: str,
        account_id: Optional[str] = None,
        org_id: Optional[str] = None,
    ) -> Optional[Connection]:
        """Strictly resolve the valid AWS connector matching `account_id` when supplied."""
        clean_acct = (account_id or "").strip()
        if not clean_acct:
            return (
                await self.get_valid_connection(user_email, org_id=org_id)
                if org_id is not None
                else await self.get_valid_connection(user_email)
            )

        engine_id = id(self.db.engine)
        norm_email = normalize_email(user_email)
        scope_key = (org_id or "").strip() or norm_email
        cache_key = (engine_id, scope_key, clean_acct)
        now_mono = time.monotonic()
        with _POOL_LOCK:
            cached = _ACCOUNT_CONN_CACHE.get(cache_key)
            if cached is not None:
                if cached[0] > now_mono:
                    _ACCOUNT_CONN_CACHE.move_to_end(cache_key)
                    return cached[1]
                _ACCOUNT_CONN_CACHE.pop(cache_key, None)

        connections = (
            await self.list_connections(user_email, org_id=org_id)
            if org_id is not None
            else await self.list_connections(user_email)
        )
        sorted_conns = sorted(
            connections,
            key=lambda x: x.lastUpdated or x.createdAt or "",
            reverse=True,
        )
        for conn in sorted_conns:
            is_valid, _, verified_acct = await self.test_connection(conn, use_cache=True)
            if is_valid and verified_acct == clean_acct:
                with _POOL_LOCK:
                    _ACCOUNT_CONN_CACHE[cache_key] = (
                        time.monotonic() + _ACCOUNT_CONN_CACHE_TTL_SECONDS,
                        conn,
                    )
                    _ACCOUNT_CONN_CACHE.move_to_end(cache_key)
                    while len(_ACCOUNT_CONN_CACHE) > _ACCOUNT_CONN_CACHE_MAX_ENTRIES:
                        _ACCOUNT_CONN_CACHE.popitem(last=False)
                return conn
        return None

    @staticmethod
    def get_platform_catalog_connection() -> Optional[Connection]:
        """Optional read-only platform IAM fallback for global AWS catalog endpoints."""
        ak = os.getenv("TESSERAK_CATALOG_AWS_ACCESS_KEY_ID", "").strip()
        sk = os.getenv("TESSERAK_CATALOG_AWS_SECRET_ACCESS_KEY", "").strip()
        if not ak or not sk:
            return None
        region = os.getenv("TESSERAK_CATALOG_AWS_REGION", "us-east-1").strip() or "us-east-1"
        return Connection(
            id="platform_catalog",
            accessKey=ak,
            secretKey=sk,
            region=region,
            accountName="Platform Read-Only Catalog",
            type="aws",
            status="connected",
            createdAt="",
            createdBy="system",
            lastUpdated="",
        )

    async def get_catalog_connection(
        self,
        user_email: str,
        account_id: Optional[str] = None,
        org_id: Optional[str] = None,
    ) -> Optional[Connection]:
        """Resolve optional platform catalog IAM key first, else user/org's valid connector."""
        platform_conn = self.get_platform_catalog_connection()
        if platform_conn:
            return platform_conn
        if account_id:
            matched = (
                await self.get_connection_for_account(user_email, account_id, org_id=org_id)
                if org_id is not None
                else await self.get_connection_for_account(user_email, account_id)
            )
            if matched:
                return matched
        return (
            await self.get_valid_connection(user_email, org_id=org_id)
            if org_id is not None
            else await self.get_valid_connection(user_email)
        )

    async def get_aws_client(
        self,
        user_email: str,
        service: str = 'eks',
        region: Optional[str] = None,
        account_id: Optional[str] = None,
        org_id: Optional[str] = None,
    ) -> Optional[Any]:
        """Get a pooled boto3 client using valid credentials strictly scoped when `account_id` is given."""
        conn = (
            await self.get_connection_for_account(user_email, account_id, org_id=org_id)
            if org_id is not None
            else await self.get_connection_for_account(user_email, account_id)
        )
        if not conn:
            return None

        return get_boto_client(
            service,
            access_key=conn.accessKey,
            secret_key=conn.secretKey,
            region=region or conn.region or 'us-east-1',
            config=AWS_CLIENT_CONFIG,
        )

    async def get_active_connection(
        self,
        user_email: str,
        org_id: Optional[str] = None,
    ) -> Optional[Connection]:
        try:
            print(f"Debug: Getting active connection for user {user_email}")
            connections = (
                await self.list_connections(user_email, org_id=org_id)
                if org_id is not None
                else await self.list_connections(user_email)
            )
            if not connections:
                print("Debug: No connections found")
                return None

            # Sort connections by creation time (newest first)
            sorted_connections = sorted(
                connections,
                key=lambda x: datetime.fromisoformat(x.createdAt),
                reverse=True
            )
            
            print(f"Debug: Found active connection with ID {sorted_connections[0].id}")
            return sorted_connections[0]
        except Exception as e:
            print(f"Debug: Error getting active connection - {str(e)}")
            return None
