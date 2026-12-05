"""Reconcile committed reservations and UID-preconditioned cleanup across workers."""
import asyncio
import logging
import re
import time

from sqlalchemy import select
from fastapi import HTTPException

from toolbox_kube import Controller, KubeFailure, admitted, public_manifest
from toolbox_policy import MANAGED, SESSION, enrollments
from toolbox_store import DEAD, Record, Store, ToolboxError


log = logging.getLogger("tesserak.toolbox")
store = None
worker = None
last_verified = 0.0
stopping = None


def get_store():
    if store is None or worker is None or worker.done() or time.monotonic() - last_verified >= 20:
        raise ToolboxError(503, "Durable toolbox reaper is not running.")
    return store


def owned(pod, row):
    meta = pod.get("metadata", {})
    labels = meta.get("labels", {})
    return (meta.get("name") == row.pod_name and meta.get("namespace") == row.hosting
            and labels.get(SESSION) == row.id and labels.get(MANAGED) == "v1" and bool(meta.get("uid")))


def reconcile(row, cfg, now):
    row.age(now)
    if cfg is None or (cfg.namespace, cfg.namespace_uid) != (row.hosting, row.namespace_uid):
        row.terminate("failed", "Enrollment unavailable; restore launcher enrollment for UID-safe cleanup.")
        return
    if row.grant_hash != cfg.fingerprint or not cfg.data["issued"] <= now < cfg.expires:
        row.terminate("expired", "Toolbox safety enrollment changed or expired.")
    with Controller(cfg) as api:
        pod = api.pod(row)
        if row.status in DEAD:
            if pod is None or (row.pod_uid and pod.get("metadata", {}).get("uid") != row.pod_uid):
                row.cleanup, row.active_key = False, None
            elif owned(pod, row) or (row.pod_uid and pod["metadata"].get("uid") == row.pod_uid):
                row.pod_uid = pod["metadata"]["uid"]
                api.delete(row.pod_name, row.pod_uid)
            else:
                row.reason = "Cleanup blocked: pod ownership could not be established."
            return
        if pod is None:
            if row.pod_uid:
                row.terminate("failed", "Owned toolbox pod disappeared.")
                return
            if row.owner not in cfg.subjects or row.target not in cfg.subjects[row.owner]:
                row.terminate("failed", "Operator toolbox enrollment was revoked.")
                return
            pod = api.create(row, now)
        if owned(pod, row) and not row.pod_uid:
            row.pod_uid = pod["metadata"]["uid"]
        if not admitted(pod, row, cfg) or pod["metadata"].get("deletionTimestamp"):
            row.terminate("failed", "Admitted pod differs from the restricted session template.")
            return
        row.manifest = public_manifest(pod)
        status = pod.get("status", {})
        phase = status.get("phase", "Pending")
        if phase in ("Succeeded", "Failed"):
            row.terminate("ended" if phase == "Succeeded" else "failed", "Toolbox container exited.")
            return
        row.ready = phase == "Running" and any(
            c.get("name") == "toolbox" and c.get("ready") is True
            for c in status.get("containerStatuses", []))
        if row.status != "starting" and not row.ready:
            row.terminate("failed", "Toolbox container is no longer ready.")
            return
        if row.status == "starting":
            row.events = api.events(row)
            if row.ready and row.certified:
                row.status, row.reason = "ready", None
            else:
                row.reason = ("Waiting for independent per-pod safety evidence." if row.ready
                              else "Waiting for scheduling, image pull and container startup.")


def tick(db, configs, stop=None):
    global last_verified
    for sid, cluster in db.candidates():
        if stop and stop.is_set():
            return
        with db.transaction() as tx:
            row = tx.scalar(select(Record).where(Record.id == sid).with_for_update(skip_locked=True))
            if row is None:
                continue
            now = db.now(tx)
            row.age(now)
            if now - row.checked < (1 if row.cleanup or row.status == "starting" else 4):
                continue
            row.checked = now
            try:
                config = configs.get(cluster)
                if row.status not in DEAD and config:
                    from cluster_access import resume_cluster_access
                    try:
                        access = asyncio.run(resume_cluster_access(row.owner, *row.scope, int(row.deadline)))
                        if row.target not in config.authorize(access):
                            raise ToolboxError(403, "Terminal grant revoked.")
                    except (HTTPException, ToolboxError):
                        row.terminate("expired", "Operator or safety enrollment is no longer authorized.")
                reconcile(row, config, db.now(tx))
            except KubeFailure as exc:
                if exc.status in (400, 401, 403, 422):
                    row.terminate("failed", "Restricted launcher denied; check admission, RBAC and namespace.")
                # Retry transport failures; an ambiguous POST always re-reads by the same name.
                log.warning("Toolbox reconciliation deferred: session=%s status=%s", sid, exc.status)
            except (OSError, ValueError, ToolboxError):
                row.terminate("failed", "Launcher trust configuration unavailable; cleanup will retry.")
        last_verified = time.monotonic()
    last_verified = time.monotonic()


def orphans(db, cfg, cursor):
    with Controller(cfg) as api:
        listing = api.list_managed(cursor)
        for pod in listing.get("items", []):
            meta = pod.get("metadata", {})
            labels = meta.get("labels", {})
            sid = labels.get(SESSION, "")
            if not (re.fullmatch(r"[a-f0-9]{32}", sid) and labels.get(MANAGED) == "v1"
                    and meta.get("namespace") == cfg.namespace and meta.get("name") == "tsbox-" + sid):
                continue
            with db.transaction() as tx:
                row = tx.scalar(select(Record).where(Record.id == sid).with_for_update())
                if row is None:
                    api.delete(meta["name"], meta["uid"])
                elif (row.status in DEAD and row.cluster == cfg.cluster and row.namespace_uid == cfg.namespace_uid
                      and row.pod_uid in (None, meta["uid"])):
                    # A timed-out POST can finish after a subsequent GET returned
                    # 404. Re-arm cleanup of that exact UID, not a replacement.
                    row.pod_uid, row.cleanup = meta["uid"], True
                    api.delete(meta["name"], meta["uid"])
        return listing.get("metadata", {}).get("continue") or None


async def reap(db, stop):
    cursor, last = {}, {}
    while not stop.is_set():
        try:
            configs = enrollments()
            await asyncio.to_thread(tick, db, configs, stop)
            for cluster, cfg in configs.items():
                if stop.is_set():
                    break
                if time.monotonic() - last.get(cluster, -60) >= 30:
                    last[cluster] = time.monotonic()
                    try:
                        cursor[cluster] = await asyncio.to_thread(orphans, db, cfg, cursor.get(cluster))
                    except (KubeFailure, OSError):
                        cursor[cluster] = None
        except Exception:
            # Never include upstream messages, headers or credential-bearing frames.
            log.warning("Toolbox reaper unavailable; no unverified fallback.")
        try:
            await asyncio.wait_for(stop.wait(), .5)
        except asyncio.TimeoutError:
            pass


async def startup_toolbox():
    global store, worker, stopping
    if not enrollments():
        try:
            from toolbox_connector import startup_connector_toolbox
            await startup_connector_toolbox()
        except Exception as exc:
            log.warning("Connector terminal startup skipped: %s", exc)
    if worker is not None and not worker.done():
        return
    # No schema initialization, Kubernetes traffic or reaper if not explicitly configured.
    try:
        if not enrollments():
            return
        from db import get_db
        db = Store(get_db().engine)
        if db.engine.dialect.name != "postgresql":
            raise RuntimeError("Toolbox requires PostgreSQL for durable multi-worker locking.")
        await asyncio.to_thread(db.initialize)
    except Exception:
        log.error("Toolbox disabled: enrollment or durable PostgreSQL reaper initialization failed.")
        return
    store = db
    stopping = asyncio.Event()
    worker = asyncio.create_task(reap(db, stopping), name="toolbox-reaper")


async def shutdown_toolbox():
    global store, worker, stopping
    try:
        from toolbox_connector import shutdown_connector_toolbox
        await shutdown_connector_toolbox()
    except Exception:
        pass
    if worker is not None:
        stopping.set()
        await worker
    worker = store = stopping = None
