"""Operator-owned toolbox API. Import the router and both lifespan callbacks from here."""
import asyncio
import codecs
import json
import logging
import math
import re
import time
from contextlib import contextmanager, suppress
from typing import Literal, Optional

from fastapi import APIRouter, Depends, HTTPException, Request, Response, WebSocket, WebSocketDisconnect
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field, model_validator
from sqlalchemy import select

from cluster_access import ClusterAccess, get_cluster_access, resume_cluster_access
from toolbox_broker import read_resource
from toolbox_connector import (
    connector_attach_ws,
    connector_end,
    connector_issue_ticket,
    connector_launch,
    connector_options,
    connector_status,
    owns_connector_session,
)
from toolbox_kube import Controller, admitted, require_stream_transport
from toolbox_policy import PROBES, VERSION, enrollments, preset_list, verify
from toolbox_store import IDLE, TICKET_TTL, Record, ToolboxError
from toolbox_worker import get_store, shutdown_toolbox, startup_toolbox


router = APIRouter(prefix="/api/kubernetes/{account_id}/{region}/{cluster_name}/terminal", tags=["Toolbox"])
PROTO = "tesserak.terminal.v1"
log = logging.getLogger("tesserak.toolbox")


class Launch(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    preset: Optional[str] = Field(None, min_length=1, max_length=48)
    image: Optional[str] = Field(None, min_length=1, max_length=512)
    namespace: str = Field("default", min_length=1, max_length=63)
    node: Optional[str] = Field(None, min_length=1, max_length=253)
    shell: Optional[Literal["bash", "sh"]] = None
    accessLevel: Optional[Literal["admin", "read"]] = None
    debugMode: Optional[bool] = None
    forceNew: Optional[bool] = None

    @model_validator(mode="after")
    def selection(self):
        if bool(self.preset) == bool(self.image):
            raise ValueError("Select exactly one image or preset.")
        return self


@contextmanager
def api_errors():
    try:
        yield
    except ToolboxError as exc:
        raise HTTPException(exc.status, str(exc), headers={"Cache-Control": "no-store"}) from None


def config_for(cluster):
    config = enrollments().get(cluster)
    if config is None:
        raise ToolboxError(503, "Toolbox is not enrolled for this cluster.")
    return config


def row_config(row):
    cfg = config_for(row.cluster)
    cfg.current()
    if cfg.fingerprint != row.grant_hash:
        raise ToolboxError(410, "Toolbox safety enrollment has changed.")
    return cfg


def cluster_for(db, sid, scope):
    if not re.fullmatch(r"[a-f0-9]{32}", sid):
        raise ToolboxError(404, "Terminal session not found.")
    with db.transaction() as tx:
        row = tx.execute(select(Record.cluster, Record.scope).where(Record.id == sid)).one_or_none()
        if row is None or list(scope) != row.scope:
            raise ToolboxError(404, "Terminal session not found.")
        return row.cluster


def private(response):
    response.headers["Cache-Control"] = "no-store"
    response.headers["Referrer-Policy"] = "no-referrer"


def _use_connector(access) -> bool:
    return getattr(access, "mode", "enrolled") == "connector" and not enrollments()


@router.get("/options")
async def options(response: Response, refresh: bool = False, access=Depends(get_cluster_access)):
    private(response)
    if _use_connector(access):
        require_stream_transport()
        return await connector_options(access, refresh=refresh)
    try:
        cfg = config_for(access.cluster_arn)
        namespaces = cfg.authorize(access)
        db = get_store()
        require_stream_transport()
        return dict(enabled=True, reason=None, presets=preset_list(cfg), namespaces=namespaces,
                    nodes=cfg.nodes, accessLevel="read", idleSeconds=IDLE, hostingNamespace=cfg.namespace,
                    activeSession=db.active(access.subject, access.cluster_arn))
    except ToolboxError as exc:
        return dict(enabled=False, reason=str(exc), presets=preset_list(), namespaces=[],
                    nodes=[], accessLevel=None, idleSeconds=IDLE, hostingNamespace=None, activeSession=None)


@router.post("/sessions")
async def launch(account_id: str, region: str, cluster_name: str, data: Launch, response: Response,
                 access=Depends(get_cluster_access)):
    private(response)
    if _use_connector(access):
        require_stream_transport()
        return await connector_launch(access, account_id, region, cluster_name, data)
    with api_errors():
        if any(v is not None for v in (data.shell, data.accessLevel, data.debugMode, data.forceNew)):
            raise ToolboxError(422, "Custom runtime options are not permitted in enrolled mode.")
        cfg = config_for(access.cluster_arn)
        allowed = cfg.authorize(access)
        if data.namespace not in allowed or (data.node is not None and data.node not in cfg.nodes):
            raise ToolboxError(403, "Target namespace or scheduling preference is not authorized.")
        image = cfg.select(data.preset, data.image)
        db = get_store()
        require_stream_transport()
        # A reviewed cluster policy cannot establish that this operator's delegated
        # EKS credentials actually work today. Test the narrowest necessary read.
        await access.api_request("GET", "/api/v1/namespaces/" + data.namespace + "/pods",
                                 params={"limit": 1}, metadata_only=True)
        return await asyncio.to_thread(db.reserve, access, (account_id, region, cluster_name), cfg,
                                       image, data.namespace, data.node)


@router.get("/sessions/{sid}")
async def status(sid: str, response: Response, access=Depends(get_cluster_access)):
    private(response)
    if _use_connector(access):
        return await connector_status(access, sid)
    with api_errors(), get_store().locked(sid, access.cluster_arn, access.subject) as (row, _):
        return row.snapshot()


@router.delete("/sessions/{sid}")
async def end(sid: str, response: Response, access=Depends(get_cluster_access)):
    private(response)
    if _use_connector(access):
        return await connector_end(access, sid)
    with api_errors(), get_store().locked(sid, access.cluster_arn, access.subject) as (row, _):
        row.terminate("ended", "Ended by operator.")
        return row.snapshot()


@router.post("/sessions/{sid}/ticket")
async def issue(sid: str, request: Request, response: Response, shell: Optional[str] = None,
                access=Depends(get_cluster_access)):
    private(response)
    if _use_connector(access):
        return await connector_issue_ticket(access, sid, shell=shell)
    with api_errors(), get_store().locked(sid, access.cluster_arn, access.subject) as (row, now):
        cfg = row_config(row)
        if row.target not in cfg.authorize(access) or request.headers.get("origin") not in cfg.origins:
            raise ToolboxError(403, "Terminal origin or namespace is not authorized.")
        return {"ticket": row.issue(now), "expiresIn": TICKET_TTL}


def audit_event(row, now, body, signature):
    row.assert_live(now)
    cfg = row_config(row)
    verify(cfg.data["runtimeAuditorKey"], body, signature)
    keys = {"version", "type", "clusterArn", "podUid", "session", "sequence", "observed", "digest", "enrollment"}
    event = body.get("type")
    if event == "verified":
        keys.add("probes")
    when, sequence = body.get("observed"), body.get("sequence")
    if (set(body) != keys or body["version"] != VERSION or body["session"] != row.id
            or not row.pod_uid or body["podUid"] != row.pod_uid or body["digest"] != row.image
            or body["enrollment"] != row.grant_hash or body["clusterArn"] != row.cluster
            or type(when) not in (int, float) or not math.isfinite(when)
            or not max(row.created, now - 5) <= when <= now
            or type(sequence) is not int or not row.sequence < sequence <= 2147483647):
        raise ToolboxError(403, "Stale or mismatched runtime safety evidence.")
    if event == "verified" and set(body["probes"]) == PROBES and row.status == "starting":
        row.certified = True
    elif event == "foreground-output" and row.certified and row.ready:
        row.activity = max(row.activity, when)
    else:
        raise ToolboxError(403, "Unrecognized safety event.")
    row.sequence = sequence


async def small_json(request):
    data = bytearray()
    async for part in request.stream():
        if len(data) + len(part) > 4096:
            raise ToolboxError(413, "Safety report too large.")
        data.extend(part)
    try:
        result = json.loads(data)
        if not isinstance(result, dict):
            raise ValueError()
        return result
    except ValueError:
        raise ToolboxError(400, "Invalid safety report.") from None


@router.post("/sessions/{sid}/evidence", status_code=204)
async def evidence(account_id: str, region: str, cluster_name: str, sid: str, request: Request):
    """Signed by an independent runtime auditor, never emitted by the shell or browser."""
    with api_errors():
        sig = request.headers.get("x-toolbox-signature", "")
        if len(sig) != 88:
            raise ToolboxError(403, "Signed runtime evidence required.")
        body = await small_json(request)

        def accept():
            db = get_store()
            cluster = cluster_for(db, sid, (account_id, region, cluster_name))
            with db.locked(sid, cluster) as (row, now):
                audit_event(row, now, body, sig)
        await asyncio.to_thread(accept)
        return Response(status_code=204, headers={"Cache-Control": "no-store"})


def local_gate(db, sid, cluster, stream_id=None):
    with db.locked(sid, cluster) as (row, now):
        row.assert_ready(now)
        cfg = row_config(row)
        if stream_id is not None:
            if row.stream_id != stream_id:
                raise ToolboxError(410, "Terminal stream is no longer active.")
            row.stream_seen = now
        # Detach values (no transaction kept open across network calls).
        return row, cfg


async def authorized(row, cfg):
    access = await resume_cluster_access(row.owner, *row.scope, int(row.deadline))
    if row.target not in cfg.authorize(access):
        raise ToolboxError(403, "Operator authorization revoked.")
    return access


def checked_controller(row, cfg):
    api = Controller(cfg)
    try:
        api.preflight()
        pod = api.pod(row)
        if not (pod and not pod["metadata"].get("deletionTimestamp") and admitted(pod, row, cfg)):
            raise ToolboxError(410, "Owned pod missing or replaced.")
        return api
    except BaseException:
        api.close()
        raise


@router.get("/sessions/{sid}/kube/{path:path}")
async def kube(account_id: str, region: str, cluster_name: str, sid: str, path: str, request: Request):
    headers = {"Cache-Control": "no-store", "X-Content-Type-Options": "nosniff"}
    try:
        auth = request.headers.get("authorization", "")
        if (not auth.startswith("Bearer ") or not 1 <= len(auth[7:]) <= 32768
                or len(request.query_params.multi_items()) != len(request.query_params)
                or request.headers.get("origin")):
            raise ToolboxError(403, "A session-bound pod identity is required.")
        db = get_store()
        cluster = await asyncio.to_thread(cluster_for, db, sid, (account_id, region, cluster_name))
        row, cfg = await asyncio.to_thread(local_gate, db, sid, cluster)

        def check_token():
            api = checked_controller(row, cfg)
            try:
                api.verify_pod_token(row, auth[7:])
            finally:
                api.close()
        await asyncio.to_thread(check_token)
        access = await authorized(row, cfg)
        data = await read_resource(access, row, cfg, path, dict(request.query_params))
        await asyncio.to_thread(local_gate, db, sid, cluster)
        return JSONResponse(data, headers=headers)
    except (HTTPException, ToolboxError) as exc:
        code = exc.status if isinstance(exc, ToolboxError) else exc.status_code
        return JSONResponse({"apiVersion": "v1", "kind": "Status", "status": "Failure",
                             "code": code, "reason": "Forbidden" if code == 403 else "Unavailable",
                             "message": "Toolbox request denied or unavailable."}, status_code=code, headers=headers)


def handshake(ws, cfg):
    origin = ws.headers.get("origin", "")
    if (ws.url.scheme != "wss" or ws.url.query or origin not in cfg.origins
            or origin != "https://" + ws.headers.get("host", "")):
        raise ToolboxError(403, "Terminal requires an enrolled same-origin TLS connection.")
    offers = ws.scope.get("subprotocols", [])
    if len(offers) != 2 or offers[0] != PROTO or not re.fullmatch(r"ticket\.[A-Za-z0-9_-]{43}", offers[1]):
        raise ToolboxError(403, "A single-use attach ticket is required.")
    return offers[1][7:]


def client_frame(raw):
    try:
        if not isinstance(raw, str) or len(raw) > 32768:
            raise ValueError()
        frame = json.loads(raw)
        if set(frame) == {"type", "data"} and frame["type"] == "input" and isinstance(frame["data"], str):
            data = frame["data"].encode("utf-8")
            if 1 <= len(data) <= 8192:
                return b"\x00" + data, True
        if set(frame) == {"type", "cols", "rows"} and frame["type"] == "resize":
            cols, rows = frame["cols"], frame["rows"]
            if all(type(n) is int and 1 <= n <= 500 for n in (cols, rows)):
                return b"\x04" + json.dumps({"Width": cols, "Height": rows}).encode(), False
    except (ValueError, KeyError, TypeError):
        pass
    raise ToolboxError(400, "Invalid or oversized terminal frame.")


@router.websocket("/sessions/{sid}/attach")
async def attach(account_id: str, region: str, cluster_name: str, sid: str, ws: WebSocket):
    if not enrollments() and await asyncio.to_thread(owns_connector_session, sid):
        await connector_attach_ws(account_id, region, cluster_name, sid, ws)
        return
    stream_id = api = cluster = db = None
    tasks = set()
    accepted = False
    try:
        db = get_store()
        cluster = await asyncio.to_thread(cluster_for, db, sid, (account_id, region, cluster_name))

        def consume():
            with db.locked(sid, cluster) as (row, now):
                cfg = row_config(row)
                token = handshake(ws, cfg)
                return row, cfg, row.attach(token, now)
        row, cfg, stream_id = await asyncio.to_thread(consume)
        await authorized(row, cfg)
        api = await asyncio.to_thread(checked_controller, row, cfg)
        async with api.attach(row) as upstream:
            if upstream.subprotocol != "v4.channel.k8s.io":
                raise ToolboxError(502, "Kubernetes PTY protocol not negotiated.")
            # Recheck ownership after the upgrade; pod names are not security identities.
            check = await asyncio.to_thread(checked_controller, row, cfg)
            check.close()
            await asyncio.to_thread(local_gate, db, sid, cluster, stream_id)
            await ws.accept(subprotocol=PROTO)
            accepted = True
            send_lock = asyncio.Lock()

            async def send(frame):
                async with send_lock:
                    await asyncio.wait_for(ws.send_json(frame), 3)

            async def input_loop():
                while True:
                    message = await ws.receive()
                    if message["type"] == "websocket.disconnect":
                        return
                    buf, qualifies = client_frame(message.get("text"))
                    await asyncio.to_thread(local_gate, db, sid, cluster, stream_id)
                    await asyncio.wait_for(upstream.send(buf), 2)
                    if qualifies:
                        def activity():
                            with db.locked(sid, cluster) as (current, now):
                                current.assert_ready(now)
                                if current.stream_id != stream_id:
                                    raise ToolboxError(410, "Terminal stream revoked.")
                                current.activity = now
                        await asyncio.to_thread(activity)

            async def output_loop():
                decoder = codecs.getincrementaldecoder("utf-8")(errors="replace")
                async for frame in upstream:
                    if not isinstance(frame, bytes) or not frame:
                        raise ToolboxError(502, "Invalid Kubernetes stream frame.")
                    if frame[0] in (1, 2):
                        await asyncio.to_thread(local_gate, db, sid, cluster, stream_id)
                        await send({"type": "output", "data": decoder.decode(frame[1:])})
                    elif frame[0] == 3:
                        return

            async def guard():
                while True:
                    get_store()
                    current, current_cfg = await asyncio.wait_for(
                        asyncio.to_thread(local_gate, db, sid, cluster, stream_id), 2)
                    await asyncio.wait_for(authorized(current, current_cfg), 2)
                    await send({"type": "status", "status": current.status,
                                "idleDeadline": current.snapshot()["idleDeadline"]})
                    await asyncio.sleep(max(0, min(1, current.deadline - time.time())))

            tasks = {asyncio.create_task(fn()) for fn in (input_loop, output_loop, guard)}
            done, _ = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
            for task in done:
                task.result()
    except (WebSocketDisconnect, asyncio.CancelledError):
        pass
    except Exception:
        if accepted:
            with suppress(Exception):
                await asyncio.wait_for(ws.send_json({"type": "error", "message": "Terminal expired, revoked or unavailable."}), 1)
    finally:
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        if stream_id:
            def detach():
                with db.locked(sid, cluster) as (row, _):
                    if row.stream_id == stream_id:
                        row.stream_id = None
                        if row.status == "ready":
                            row.status = "disconnected"
            with suppress(Exception):
                await asyncio.to_thread(detach)
        if api:
            api.close()
        with suppress(Exception):
            await ws.close(code=1000 if accepted else 1008)
