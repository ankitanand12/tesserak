"""Shared Kubernetes v4.channel.k8s.io WebSocket exec PTY relay for FastAPI WebSockets."""
import asyncio
import codecs
import inspect
import json
import time
from typing import Any, Callable, Optional
from urllib.parse import urlencode

from fastapi import WebSocket, WebSocketDisconnect
from websockets.asyncio.client import connect as ws_connect


TERMINAL_SUBPROTOCOL = "tesserak.terminal.v1"


def build_exec_cmd(shell: str) -> list[str]:
    if shell == "sh":
        return ["/bin/sh"]
    return ["/bin/sh", "-c", "command -v bash >/dev/null 2>&1 && exec bash || exec sh"]


async def relay_k8s_exec(
    client_ws: WebSocket,
    *,
    endpoint: str,
    tls_context,
    bearer_token: str,
    namespace: str,
    pod_name: str,
    shell: str = "bash",
    container: Optional[str] = None,
    idle_deadline_fn: Optional[Callable[[], Optional[float]]] = None,
    on_user_input: Optional[Callable[[], None]] = None,
    on_tick_check: Optional[Callable[[], Optional[dict]]] = None,
    on_disconnect: Optional[Callable[[], Any]] = None,
) -> None:
    """Connect to Kubernetes /exec WebSocket and bi-directionally relay TTY bytes & resizes."""
    cmd = build_exec_cmd(shell)
    params: list[tuple[str, str]] = [
        ("stdin", "true"),
        ("stdout", "true"),
        ("stderr", "true"),
        ("tty", "true"),
    ]
    if container:
        params.append(("container", container))
    for part in cmd:
        params.append(("command", part))

    upstream_url = (
        "wss"
        + endpoint[5:].rstrip("/")
        + f"/api/v1/namespaces/{namespace}/pods/{pod_name}/exec?"
        + urlencode(params)
    )

    accepted = False
    tasks: set[asyncio.Task] = set()
    try:
        async with ws_connect(
            upstream_url,
            ssl=tls_context,
            additional_headers={"Authorization": "Bearer " + bearer_token},
            subprotocols=["v4.channel.k8s.io"],
            max_size=1048576,
            max_queue=16,
            open_timeout=8,
            close_timeout=2,
            ping_interval=20,
            ping_timeout=20,
        ) as upstream:
            await client_ws.accept(subprotocol=TERMINAL_SUBPROTOCOL)
            accepted = True
            send_lock = asyncio.Lock()

            async def send_frame(frame: dict) -> None:
                async with send_lock:
                    await asyncio.wait_for(client_ws.send_json(frame), 3)

            async def input_loop() -> None:
                while True:
                    msg = await client_ws.receive()
                    if msg["type"] == "websocket.disconnect":
                        return
                    raw = msg.get("text")
                    if not raw:
                        continue
                    if len(raw) > 32768:
                        continue
                    data = json.loads(raw)
                    kind = data.get("type")
                    if kind == "input" and isinstance(data.get("data"), str):
                        payload = data["data"].encode("utf-8")
                        if 1 <= len(payload) <= 8192:
                            await asyncio.wait_for(upstream.send(b"\x00" + payload), 3)
                            if on_user_input:
                                await asyncio.to_thread(on_user_input)
                    elif kind == "resize":
                        cols = int(data.get("cols", 80))
                        rows = int(data.get("rows", 24))
                        if 1 <= cols <= 500 and 1 <= rows <= 500:
                            await asyncio.wait_for(
                                upstream.send(b"\x04" + json.dumps({"Width": cols, "Height": rows}).encode("utf-8")),
                                3,
                            )

            async def output_loop() -> None:
                decoder = codecs.getincrementaldecoder("utf-8")(errors="replace")
                async for frame in upstream:
                    if not isinstance(frame, bytes) or not frame:
                        continue
                    channel = frame[0]
                    if channel in (1, 2):
                        text = decoder.decode(frame[1:])
                        if text:
                            await send_frame({"type": "output", "data": text})
                    elif channel == 3:
                        err_text = frame[1:].decode("utf-8", errors="replace").strip()
                        if err_text:
                            try:
                                parsed = json.loads(err_text)
                                if parsed.get("status") == "Success":
                                    await send_frame({
                                        "type": "status",
                                        "status": "exited",
                                        "code": "SHELL_EXITED",
                                        "message": "Shell exited cleanly.",
                                    })
                                elif parsed.get("status") == "Failure" and parsed.get("message"):
                                    await send_frame({"type": "error", "message": str(parsed["message"])})
                            except Exception:
                                pass
                        return

            coros = [input_loop(), output_loop()]
            if on_tick_check or idle_deadline_fn:
                async def guard_loop() -> None:
                    while True:
                        if on_tick_check:
                            status_payload = await asyncio.to_thread(on_tick_check)
                            if status_payload:
                                await send_frame(status_payload)
                                if status_payload.get("type") == "error":
                                    return
                        elif idle_deadline_fn:
                            dl = idle_deadline_fn()
                            if dl is not None:
                                await send_frame({"type": "status", "idleDeadline": dl, "status": "ready"})
                                if dl <= time.time():
                                    await send_frame({
                                        "type": "error",
                                        "code": "IDLE_EXPIRED",
                                        "message": "Terminal session expired after inactivity.",
                                    })
                                    return
                        await asyncio.sleep(1.0)
                coros.append(guard_loop())

            tasks = {asyncio.create_task(c) for c in coros}
            done, _ = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
            for t in done:
                exc = t.exception()
                if exc and not isinstance(exc, (WebSocketDisconnect, asyncio.CancelledError)):
                    raise exc
    except (WebSocketDisconnect, asyncio.CancelledError):
        pass
    except Exception as exc:
        if accepted:
            try:
                await asyncio.wait_for(
                    client_ws.send_json({"type": "error", "message": f"Terminal connection closed: {exc}"}),
                    1,
                )
            except Exception:
                pass
    finally:
        for t in tasks:
            t.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        if on_disconnect is not None:
            try:
                res = on_disconnect()
                if inspect.isawaitable(res):
                    await res
            except Exception:
                pass
        try:
            await client_ws.close(code=1000 if accepted else 1008)
        except Exception:
            pass
