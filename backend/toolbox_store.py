"""Durable toolbox metadata. No terminal bytes, access tokens or AWS credentials."""
import hashlib
import secrets
import time
import uuid
from contextlib import contextmanager
from datetime import datetime, timezone

from sqlalchemy import Boolean, Column, Float, Integer, JSON, String, or_, select, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import DeclarativeBase, Session


IDLE = 300
HARD = 3600
START_TIMEOUT = 120
TICKET_TTL = 20
DEAD = {"ended", "expired", "failed"}


class ToolboxError(Exception):
    def __init__(self, status, message):
        super().__init__(message)
        self.status = status


class Base(DeclarativeBase):
    pass


class Record(Base):
    __tablename__ = "toolbox_sessions_v1"
    id = Column(String(32), primary_key=True)
    owner = Column(String(512), nullable=False)
    cluster = Column(String(512), nullable=False, index=True)
    scope = Column(JSON, nullable=False)
    active_key = Column(String(64), unique=True)
    image = Column(String(512), nullable=False)
    target = Column(String(63), nullable=False)
    node = Column(String(253))
    hosting = Column(String(63), nullable=False)
    grant_hash = Column(String(64), nullable=False)
    namespace_uid = Column(String(64), nullable=False)
    pod_uid = Column(String(64))
    status = Column(String(24), nullable=False)
    reason = Column(String(256))
    cleanup = Column(Boolean, nullable=False)
    created = Column(Float, nullable=False)
    activity = Column(Float, nullable=False)
    hard = Column(Float, nullable=False)
    checked = Column(Float, nullable=False, default=0.0, index=True)
    certified = Column(Boolean, nullable=False, default=False)
    ready = Column(Boolean, nullable=False, default=False)
    sequence = Column(Integer, nullable=False, default=0)
    ticket_hash = Column(String(64))
    ticket_exp = Column(Float)
    stream_id = Column(String(64))
    stream_seen = Column(Float)
    events = Column(JSON, nullable=False, default=list)
    manifest = Column(JSON)

    @property
    def pod_name(self):
        return "tsbox-" + self.id

    @property
    def deadline(self):
        return min(self.activity + IDLE, self.hard)

    def terminate(self, state, reason):
        if self.status not in DEAD:
            self.status, self.reason, self.cleanup = state, reason, True
            self.ticket_hash = self.stream_id = None

    def age(self, now):
        if now >= self.deadline:
            self.terminate("expired", "Session deadline reached.")
        elif self.status == "starting" and now >= self.created + START_TIMEOUT:
            self.terminate("failed", "Pod readiness or independent safety verification timed out.")
        elif self.stream_id and now >= self.stream_seen + 10:
            self.stream_id = None
            if self.status == "ready":
                self.status = "disconnected"

    def assert_live(self, now):
        self.age(now)
        if self.status in DEAD:
            raise ToolboxError(410, "Terminal session is no longer active.")

    def issue(self, now):
        self.assert_ready(now)
        ticket = secrets.token_urlsafe(32)
        self.ticket_hash, self.ticket_exp = digest(ticket), min(now + TICKET_TTL, self.deadline)
        return ticket

    def attach(self, ticket, now):
        self.assert_ready(now)
        if (not self.ticket_hash or now >= self.ticket_exp
                or not secrets.compare_digest(self.ticket_hash, digest(ticket))):
            raise ToolboxError(403, "Invalid or expired terminal ticket.")
        if self.stream_id:
            raise ToolboxError(409, "Another tab is attached.")
        self.ticket_hash = None
        self.stream_id, self.stream_seen = secrets.token_hex(16), now
        self.status = "ready"
        return self.stream_id

    def assert_ready(self, now):
        self.assert_live(now)
        if not (self.certified and self.ready and self.pod_uid):
            raise ToolboxError(409, "Waiting for pod readiness and independent safety verification.")

    def snapshot(self):
        def instant(t):
            return datetime.fromtimestamp(t, timezone.utc).isoformat()
        return dict(id=self.id, status=self.status, namespace=self.target, node=self.node,
                    image=self.image, podName=self.pod_name, podUid=self.pod_uid,
                    hostingNamespace=self.hosting, accessLevel="read", idleDeadline=instant(self.deadline),
                    hardDeadline=instant(self.hard), cleanupPending=self.cleanup, reason=self.reason,
                    events=self.events or [], manifest=self.manifest)


def digest(value):
    return hashlib.sha256(value.encode()).hexdigest()


class Store:
    def __init__(self, engine):
        self.engine = engine

    def initialize(self):
        with self.engine.begin() as conn:
            if conn.dialect.name == "postgresql":
                conn.execute(text("SELECT pg_advisory_xact_lock(21364, 7718)"))
            Base.metadata.create_all(conn)

    def now(self, tx):
        if self.engine.dialect.name == "postgresql":
            return float(tx.scalar(text("SELECT EXTRACT(EPOCH FROM clock_timestamp())")))
        return time.time()

    @contextmanager
    def transaction(self):
        with Session(self.engine, expire_on_commit=False) as tx, tx.begin():
            yield tx

    @contextmanager
    def locked(self, sid, cluster, owner=None):
        with self.transaction() as tx:
            q = select(Record).where(Record.id == sid, Record.cluster == cluster)
            if owner is not None:
                q = q.where(Record.owner == owner)
            row = tx.scalar(q.with_for_update())
            if row is None:
                raise ToolboxError(404, "Terminal session not found.")
            now = self.now(tx)
            row.age(now)
            yield row, now

    def reserve(self, access, scope, config, image, target, node):
        key = digest(access.subject + "\0" + access.cluster_arn)
        # A committed reservation always precedes external pod creation.
        for attempt in range(2):
            try:
                with self.transaction() as tx:
                    prior = tx.scalar(select(Record).where(Record.active_key == key).with_for_update())
                    now = self.now(tx)
                    if prior:
                        prior.age(now)
                        if prior.status in DEAD:
                            raise ToolboxError(409, "Previous pod cleanup is pending. Retry after deletion.")
                        if (prior.image, prior.target, prior.node, prior.grant_hash) != (
                                image, target, node, config.fingerprint):
                            raise ToolboxError(409, "End the active terminal before changing its configuration.")
                        return prior.snapshot()
                    hard = min(now + HARD, access.expires_at, config.expires)
                    if hard <= now + 5:
                        raise ToolboxError(403, "Operator authorization or cluster enrollment is expiring.")
                    row = Record(id=uuid.uuid4().hex, owner=access.subject, cluster=access.cluster_arn,
                                 scope=list(scope), active_key=key, image=image, target=target, node=node,
                                 grant_hash=config.fingerprint, namespace_uid=config.namespace_uid,
                                 hosting=config.namespace, status="starting", cleanup=False,
                                 created=now, activity=now, hard=hard, checked=0)
                    tx.add(row)
                    tx.flush()
                    return row.snapshot()
            except IntegrityError:
                if attempt:
                    raise

    def candidates(self, limit=32):
        with self.transaction() as tx:
            return list(tx.execute(select(Record.id, Record.cluster)
                                   .where(or_(Record.active_key.is_not(None), Record.cleanup.is_(True)))
                                   .order_by(Record.checked).limit(limit)))

    def active(self, owner, cluster):
        key = digest(owner + "\0" + cluster)
        with self.transaction() as tx:
            row = tx.scalar(select(Record).where(Record.active_key == key).with_for_update())
            if row:
                row.age(self.now(tx))
                return row.snapshot()
