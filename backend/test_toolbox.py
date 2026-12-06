"""Offline contract tests. SQLite and the fake control plane are never live adapters."""
import asyncio
import base64
import copy
import json
import os
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.pool import StaticPool

import toolbox
from cluster_access import get_cluster_access
from toolbox_broker import read_resource
from toolbox_kube import Controller, admitted
from toolbox_policy import AUDIENCE, PROBES, REPORTS, Enrollment, canonical, enrollments, pod_template
from toolbox_store import Store, ToolboxError
from toolbox_worker import orphans, reconcile, tick


START = 1000000000
SCOPE = ("123456789012", "us-east-1", "demo")
ARN = "arn:aws:eks:us-east-1:123456789012:cluster/demo"
IMAGE = "registry.example.org/platform/toolbox@sha256:" + "a" * 64
BASE = "/api/kubernetes/" + "/".join(SCOPE) + "/terminal"


class Fixture(unittest.TestCase):
    def setUp(self):
        private = Ed25519PrivateKey.generate()
        self.sign = lambda value: base64.b64encode(private.sign(canonical(value))).decode()
        key = private.public_key().public_bytes(serialization.Encoding.Raw, serialization.PublicFormat.Raw)
        self.cfg = Enrollment({
            "version": "toolbox/v1", "issued": START - 10, "expires": START + 6000, "clusterArn": ARN,
            "evidence": {k: "a" * 64 for k in REPORTS}, "hostingNamespace": "tesserak-boxes",
            "hostingNamespaceUid": "namespace-uid", "endpoint": "https://cluster.example.org",
            "brokerOrigin": "https://terminal.example.org", "browserOrigins": ["https://terminal.example.org"],
            "subjects": {"alice": ["dev"], "bob": ["dev"]}, "nodes": ["node-a"],
            "sandboxServiceAccount": "no-rbac", "controllerUsername": "system:serviceaccount:ops:launch",
            "caSha256": "b" * 64, "caFile": "/fixture/ca", "controllerTokenFile": "/fixture/controller",
            "runtimeAuditorKey": base64.b64encode(key).decode(),
            "images": [{"digest": IMAGE, "platform": "amd64", "shell": "/bin/sh", "preset": "ubuntu",
                        "references": ["registry.example.org/platform/toolbox:1"]}]})
        self.access = SimpleNamespace(subject="alice", cluster_arn=ARN, namespace=None,
                                      endpoint=self.cfg.endpoint, ca_sha256=self.cfg.ca_pin,
                                      expires_at=START + 6500, api_request=AsyncMock())
        self.db = Store(create_engine("sqlite://", poolclass=StaticPool,
                                     connect_args={"check_same_thread": False}))
        self.db.initialize()
        self.addCleanup(self.db.engine.dispose)
        self.clock = patch("toolbox_policy.time.time", return_value=START).start()
        self.addCleanup(patch.stopall)
        patch("toolbox.enrollments", return_value={ARN: self.cfg}).start()
        patch("toolbox.get_store", return_value=self.db).start()
        patch("toolbox.require_stream_transport").start()

    def reserve(self):
        return self.db.reserve(self.access, SCOPE, self.cfg, IMAGE, "dev", None)["id"]

    def ready(self):
        sid = self.reserve()
        with self.db.locked(sid, ARN) as (row, _):
            row.pod_uid, row.ready, row.certified, row.status = "pod-original", True, True, "ready"
        return sid

    def observation(self, row, kind, when, seq):
        data = {"version": "toolbox/v1", "type": kind, "clusterArn": ARN, "podUid": row.pod_uid,
                "session": row.id, "sequence": seq, "observed": when, "digest": IMAGE,
                "enrollment": row.grant_hash}
        if kind == "verified":
            data["probes"] = sorted(PROBES)
        return data

    def client(self):
        app = FastAPI()
        app.include_router(toolbox.router)
        app.dependency_overrides[get_cluster_access] = lambda: self.access
        return TestClient(app, base_url="https://terminal.example.org")


class Lifecycle(Fixture):
    def test_get_never_launches_and_duplicate_post_is_idempotent(self):
        with self.client() as c:
            opts = c.get(BASE + "/options").json()
            self.assertTrue(opts["enabled"])
            self.assertFalse(next(p for p in opts["presets"] if p["id"] == "k9s")["available"])
            self.assertEqual(self.db.candidates(), [])
            self.assertEqual(c.get(BASE + "/sessions/" + "a" * 32).status_code, 404)
            url = BASE + "/sessions"
            args = {"preset": "ubuntu", "namespace": "dev"}
            a, b = c.post(url, json=args), c.post(url, json=args)
            self.assertEqual(a.status_code, 200, a.text)
            self.assertEqual(a.json()["id"], b.json()["id"])
            self.assertEqual(len(self.db.candidates()), 1)
            self.assertEqual(c.post(url, json={**args, "node": "node-a"}).status_code, 409)
            self.assertEqual(c.post(url, json={**args, "image": IMAGE}).status_code, 422)
            self.assertEqual(c.post(url, json={**args, "shell": "/custom"}).status_code, 422)
            self.assertEqual(c.post(url, json={"namespace": "dev", "image": "evil.host/any:latest"}).status_code, 422)
            self.assertEqual(c.post(url, json={**args, "node": "node-b"}).status_code, 403)
            self.assertEqual(c.post(url, json={**args, "namespace": "kube-system"}).status_code, 403)

    def test_disabled_or_failed_operator_read_never_reserves(self):
        with self.client() as c:
            with patch("toolbox.enrollments", return_value={}):
                self.assertFalse(c.get(BASE + "/options").json()["enabled"])
                self.assertEqual(c.post(BASE + "/sessions", json={"namespace": "dev", "preset": "ubuntu"}).status_code, 503)
            self.access.api_request.side_effect = HTTPException(403, "denied")
            self.assertEqual(c.post(BASE + "/sessions", json={"namespace": "dev", "preset": "ubuntu"}).status_code, 403)
            self.assertFalse(self.db.candidates())

    def test_owner_scope_and_single_use_ticket(self):
        sid = self.ready()
        with self.assertRaises(ToolboxError), self.db.locked(sid, ARN, "bob"):
            pass
        for scope in [(SCOPE[0], "us-west-2", SCOPE[2]), ("111111111111", *SCOPE[1:])]:
            with self.assertRaises(ToolboxError):
                toolbox.cluster_for(self.db, sid, scope)
        with self.db.locked(sid, ARN) as (row, now):
            ticket = row.issue(now)
            self.assertNotEqual(row.ticket_hash, ticket)
            stream = row.attach(ticket, now + 1)
            row.stream_id = None
            with self.assertRaises(ToolboxError):
                row.attach(ticket, now + 2)
            expired = row.issue(now + 3)
            with self.assertRaises(ToolboxError):
                row.attach(expired, now + 23)
            self.assertEqual(row.activity, START)
            self.assertTrue(stream)

    def test_idle_299_300_and_signed_foreground_only(self):
        sid = self.ready()
        with self.db.locked(sid, ARN) as (row, now):
            row.assert_live(now + 299)
            msg = self.observation(row, "foreground-output", now + 299, 2)
            with self.assertRaises(ToolboxError):
                toolbox.audit_event(row, now + 299, msg, self.sign({}))
            bg = {**msg, "type": "background-output"}
            with self.assertRaises(ToolboxError):
                toolbox.audit_event(row, now + 299, bg, self.sign(bg))
            self.assertEqual(row.deadline, START + 300)
            toolbox.audit_event(row, now + 299, msg, self.sign(msg))
            with self.assertRaises(ToolboxError):
                toolbox.audit_event(row, now + 299, msg, self.sign(msg))
            self.assertEqual(row.deadline, START + 599)
            row.assert_ready(now + 598)
            with self.assertRaises(ToolboxError):
                row.assert_live(now + 599)
            self.assertEqual(row.status, "expired")
            self.assertTrue(row.cleanup)

    def test_reconnect_and_background_never_extend_and_new_store_uses_deadline(self):
        sid = self.ready()
        with self.db.locked(sid, ARN) as (row, now):
            ticket = row.issue(now + 290)
            row.attach(ticket, now + 291)
            row.stream_id = None
            self.assertEqual(row.activity, now)
        self.clock.return_value += 300
        fresh_worker = Store(self.db.engine)
        with fresh_worker.locked(sid, ARN) as (row, now):
            self.assertEqual(row.status, "expired")
            with self.assertRaises(ToolboxError):
                row.issue(now)
            self.assertIsNone(row.stream_id)

    def test_uncertified_pod_cannot_attach_or_use_broker(self):
        sid = self.reserve()
        with self.db.locked(sid, ARN) as (row, now):
            row.pod_uid, row.ready = "id", True
            with self.assertRaises(ToolboxError):
                row.assert_ready(now)
            data = self.observation(row, "verified", now, 1)
            bogus = {**data, "podUid": "other-id"}
            with self.assertRaises(ToolboxError):
                toolbox.audit_event(row, now, bogus, self.sign(bogus))
            toolbox.audit_event(row, now, data, self.sign(data))
            self.assertTrue(row.certified)

    def test_persistent_pty_bridge_ctrl_c_resize_reconnect_and_idle_close(self):
        sid = self.ready()
        self.clock.return_value += 299
        transcripts = []

        async def run_socket(advance):
            with self.db.locked(sid, ARN) as (row, now):
                ticket = row.issue(now)
            incoming, outgoing = asyncio.Queue(), asyncio.Queue()
            sent, channels = [], []

            class Upstream:
                subprotocol = "v4.channel.k8s.io"

                async def __aenter__(self):
                    return self

                async def __aexit__(self, *_):
                    pass

                def __aiter__(self):
                    return self

                async def __anext__(self):
                    return await outgoing.get()

                async def send(self, data):
                    channels.append(data)
                    if data[0] == 4:
                        await outgoing.put(b"\x01frame")

            ws = SimpleNamespace(url=SimpleNamespace(scheme="wss", query=""),
                                 headers={"origin": "https://terminal.example.org", "host": "terminal.example.org"},
                                 scope={"subprotocols": [toolbox.PROTO, "ticket." + ticket]},
                                 accept=AsyncMock(), close=AsyncMock(), receive=incoming.get)

            async def sink(frame):
                sent.append(frame)
                if frame.get("type") == "output" and not advance:
                    await incoming.put({"type": "websocket.disconnect"})
                elif frame.get("type") == "output":
                    self.clock.return_value += 300

            ws.send_json = sink
            api = MagicMock()
            api.attach.return_value = Upstream()
            if not advance:
                await incoming.put({"type": "websocket.receive", "text": '{"type":"input","data":"\\u0003"}'})
            await incoming.put({"type": "websocket.receive", "text": '{"type":"resize","cols":80,"rows":24}'})
            with patch("toolbox.checked_controller", return_value=api), \
                    patch("toolbox.resume_cluster_access", AsyncMock(return_value=self.access)):
                await asyncio.wait_for(toolbox.attach(*SCOPE, sid, ws), 5)
            ws.accept.assert_awaited_once_with(subprotocol=toolbox.PROTO)
            ws.close.assert_awaited()
            transcripts.append((sent, channels))

        asyncio.run(run_socket(False))
        with self.db.locked(sid, ARN) as (row, _):
            self.assertEqual(row.activity, START + 299)
            self.assertEqual(row.status, "disconnected")
            self.assertEqual(row.pod_uid, "pod-original")
        asyncio.run(run_socket(True))
        with self.db.locked(sid, ARN) as (row, _):
            self.assertEqual((row.status, row.activity), ("expired", START + 299))
            self.assertEqual(row.pod_uid, "pod-original")
        self.assertIn(b"\x00\x03", transcripts[0][1])
        self.assertIn({"type": "output", "data": "frame"}, transcripts[0][0])
        self.assertEqual([msg[0] for msg in transcripts[1][1]], [4])

    def test_scoped_broker_refuses_revoked_and_cross_cluster_tokens(self):
        sid = self.ready()
        with self.client() as c, patch("toolbox.checked_controller") as factory, \
                patch("toolbox.resume_cluster_access", AsyncMock(return_value=self.access)):
            bearer = {"Authorization": "Bearer pod-fixture"}
            url = BASE + "/sessions/" + sid + "/kube/api/v1"
            self.assertEqual(c.get(url.replace("us-east-1", "us-west-2"), headers=bearer).status_code, 404)
            factory.assert_not_called()
            self.assertEqual(c.get(url, headers=bearer).status_code, 200)
            factory.return_value.verify_pod_token.assert_called_once()
            self.assertEqual(c.delete(BASE + "/sessions/" + sid).json()["status"], "ended")
            self.assertEqual(c.get(url, headers=bearer).status_code, 410)
            self.assertEqual(factory.call_count, 1)

    def test_reaper_retry_delete_preconditions_and_no_replacement_deletion(self):
        sid = self.ready()
        with self.db.locked(sid, ARN) as (row, now), patch("toolbox_worker.Controller") as factory:
            api = factory.return_value.__enter__.return_value
            pod = pod_template(row, self.cfg, now)
            pod["metadata"]["uid"] = row.pod_uid
            api.pod.return_value = pod
            row.terminate("ended", "test")
            api.delete.side_effect = OSError("unavailable")
            with self.assertRaises(OSError):
                reconcile(row, self.cfg, now)
            self.assertTrue(row.cleanup)
            api.delete.side_effect = None
            reconcile(row, self.cfg, now + 1)
            api.delete.assert_called_with(row.pod_name, "pod-original")
            self.assertTrue(row.cleanup)
            pod["metadata"]["uid"] = "replacement"
            reconcile(row, self.cfg, now + 2)
            self.assertEqual(api.delete.call_count, 2)
            self.assertFalse(row.cleanup)
        self.assertNotEqual(self.reserve(), sid)

    def test_orphan_scan_recovers_late_create_after_old_reservation_ended(self):
        sid = self.reserve()
        with self.db.locked(sid, ARN) as (row, now):
            pod = pod_template(row, self.cfg, now)
            pod["metadata"]["uid"] = "late-uid"
            row.terminate("ended", "cancelled while POST in flight")
            row.cleanup, row.active_key = False, None
        with patch("toolbox_worker.Controller") as factory:
            api = factory.return_value.__enter__.return_value
            api.list_managed.return_value = {"items": [pod]}
            orphans(self.db, self.cfg, None)
            api.delete.assert_called_once_with("tsbox-" + sid, "late-uid")
            pod["metadata"]["uid"] = "unrelated-replacement"
            orphans(self.db, self.cfg, None)
            self.assertEqual(api.delete.call_count, 1)

    def test_disconnected_revocation_terminates_without_browser(self):
        sid = self.ready()
        with patch("cluster_access.resume_cluster_access", AsyncMock(side_effect=HTTPException(403))), \
                patch("toolbox_worker.Controller") as factory:
            api = factory.return_value.__enter__.return_value
            with self.db.locked(sid, ARN) as (row, now):
                pod = pod_template(row, self.cfg, now)
                pod["metadata"]["uid"] = row.pod_uid
                api.pod.return_value = pod
            tick(self.db, {ARN: self.cfg})
            api.delete.assert_called_once_with("tsbox-" + sid, "pod-original")
            with self.db.locked(sid, ARN) as (row, _):
                self.assertEqual(row.status, "expired")
                self.assertTrue(row.cleanup)


class TrustBoundary(Fixture):
    def test_pod_short_name_cluster_list_propagates_operator_rbac_denial(self):
        sid = self.ready()
        with self.client() as c, patch("toolbox.checked_controller"), \
                patch("toolbox.resume_cluster_access", AsyncMock(return_value=self.access)):
            bearer = {"Authorization": "Bearer pod-fixture"}
            root = BASE + "/sessions/" + sid + "/kube"
            core = c.get(root + "/api/v1", headers=bearer)
            self.assertEqual(core.status_code, 200)
            pods = next(r for r in core.json()["resources"] if r["name"] == "pods")
            self.assertIn("po", pods["shortNames"])
            self.access.api_request.side_effect = HTTPException(403, "operator cannot list at cluster scope")
            denied = c.get(root + "/api/v1/pods?limit=500", headers=bearer)
            self.assertEqual((denied.status_code, denied.json()["reason"]), (403, "Forbidden"))
            self.access.api_request.assert_awaited_once_with("GET", "/api/v1/pods", params={"limit": 500},
                                                           metadata_only=True)
            self.access.api_request.reset_mock(side_effect=True)
            self.access.api_request.return_value = {"kind": "PartialObjectMetadataList", "items": [
                {"metadata": {"name": "worker", "namespace": "dev"}},
                {"metadata": {"name": "internal", "namespace": "kube-system"}}]}
            allowed = c.get(root + "/api/v1/pods?limit=500", headers=bearer)
            self.assertEqual(allowed.status_code, 200)
            self.assertEqual(allowed.json()["items"], [{"apiVersion": "v1", "kind": "Pod",
                              "metadata": {"name": "worker", "namespace": "dev"}}])

    def test_enrollment_signature_and_expiry_are_both_required(self):
        env = {"TESSERAK_TOOLBOX_ENROLLMENT_FILE": "/fixture/not-read",
               "TESSERAK_TOOLBOX_ENROLLMENT_KEY": self.cfg.data["runtimeAuditorKey"]}
        with patch.dict(os.environ, env), patch("toolbox_policy.Path.read_text") as read:
            data = copy.deepcopy(self.cfg.data)
            envelope = {"enrollment": data, "signature": self.sign(data)}
            read.return_value = json.dumps([envelope])
            enrollments()[ARN].authorize(self.access)
            data["subjects"]["alice"] = ["other"]
            read.return_value = json.dumps([envelope])
            with self.assertRaises(ToolboxError):
                enrollments()
            envelope["signature"] = self.sign(data)
            read.return_value = json.dumps([envelope])
            self.clock.return_value = data["expires"]
            with self.assertRaises(ToolboxError):
                enrollments()[ARN].authorize(self.access)

    def test_mutated_pod_never_passes_admission_postcheck(self):
        with self.db.locked(self.ready(), ARN) as (row, now):
            pod = pod_template(row, self.cfg, now)
            pod["metadata"]["uid"] = row.pod_uid
            self.assertTrue(admitted(pod, row, self.cfg))
            spec = pod["spec"]
            token = spec["volumes"][2]["projected"]["sources"][0]["serviceAccountToken"]
            self.assertEqual(token, {"audience": AUDIENCE, "expirationSeconds": 600, "path": "token"})
            self.assertFalse(spec["automountServiceAccountToken"])
            for change in [{"hostPID": True}, {"initContainers": [{}]}, {"serviceAccountName": "default"},
                           {"volumes": [{"name": "escape", "hostPath": {"path": "/"}}]},
                           {"containers": [*spec["containers"], {"name": "injected"}]}]:
                modified = copy.deepcopy(pod)
                modified["spec"].update(change)
                self.assertFalse(admitted(modified, row, self.cfg))

    def test_launch_request_cannot_choose_controller_or_custom_runtime(self):
        config = copy.deepcopy(self.cfg.data)
        config["images"][0]["digest"] = "registry.example.org/platform/toolbox:latest"
        with self.assertRaises(ToolboxError):
            Enrollment(config)
        self.assertEqual(self.cfg.select(None, "registry.example.org/platform/toolbox:1"), IMAGE)
        self.access.ca_sha256 = "f" * 64
        with self.assertRaises(ToolboxError):
            self.cfg.authorize(self.access)

    def test_forged_callbacks_and_misbound_pod_token_fail(self):
        with self.db.locked(self.ready(), ARN) as (row, now):
            api = object.__new__(Controller)
            api.cfg = self.cfg
            api.request = MagicMock(return_value={"status": {"authenticated": True, "audiences": [AUDIENCE],
                "user": {"username": "system:serviceaccount:tesserak-boxes:no-rbac", "extra": {
                    "authentication.kubernetes.io/pod-name": [row.pod_name],
                    "authentication.kubernetes.io/pod-uid": ["not-our-uid"]}}}})
            with self.assertRaises(ToolboxError):
                api.verify_pod_token(row, "fixture")
            body = self.observation(row, "foreground-output", now, 1)
            with self.assertRaises(ToolboxError):
                toolbox.audit_event(row, now, body, "unsigned")

    def test_read_facade_scope_metadata_and_denied_paths(self):
        with self.db.locked(self.ready(), ARN) as (row, _):
            self.access.api_request.return_value = {"items": [{"metadata": {
                "name": n, "namespace": n, "annotations": {"sensitive": "never return"}}}
                for n in ("dev", "kube-system", "unapproved")]}
            result = asyncio.run(read_resource(self.access, row, self.cfg, "api/v1/pods", {"limit": "10"}))
            self.assertEqual(result["items"], [{"apiVersion": "v1", "kind": "Pod",
                                                "metadata": {"name": "dev", "namespace": "dev"}}])
            self.access.api_request.assert_awaited_once_with("GET", "/api/v1/pods", params={"limit": 10}, metadata_only=True)
            for path in ["api/v1/secrets", "api/v1/namespaces/dev/pods/x/exec",
                         "api/v1/namespaces/kube-system/services", "api/v1/namespaces/other/pods",
                         "api/v1/namespaces/dev/pods/../../secrets", "apis/apps/v1/pods"]:
                with self.assertRaises(ToolboxError):
                    asyncio.run(read_resource(self.access, row, self.cfg, path, {}))
            self.access.namespace = "dev"
            with self.assertRaises(ToolboxError):
                asyncio.run(read_resource(self.access, row, self.cfg, "api/v1/pods", {}))
            self.assertEqual(self.access.api_request.await_count, 1)

    def test_stream_origin_protocol_frames_and_input_limits(self):
        ws = SimpleNamespace(url=SimpleNamespace(scheme="wss", query=""),
                             headers={"origin": "https://terminal.example.org", "host": "terminal.example.org"},
                             scope={"subprotocols": [toolbox.PROTO, "ticket." + "a" * 43]})
        self.assertEqual(toolbox.handshake(ws, self.cfg), "a" * 43)
        ws.url.query = "token=anything"
        with self.assertRaises(ToolboxError):
            toolbox.handshake(ws, self.cfg)
        ws.url.query = ""
        ws.headers["origin"] = "https://evil.example.org"
        with self.assertRaises(ToolboxError):
            toolbox.handshake(ws, self.cfg)
        self.assertEqual(toolbox.client_frame(json.dumps({"type": "input", "data": "\x03"})), (b"\x00\x03", True))
        resize, qualifies = toolbox.client_frame(json.dumps({"type": "resize", "cols": 90, "rows": 30}))
        self.assertEqual(json.loads(resize[1:]), {"Width": 90, "Height": 30})
        self.assertFalse(qualifies)
        for f in [{"type": "ping"}, {"type": "input", "data": "x"*8193}, {"type": "foreground-output"},
                  {"type": "resize", "cols": True, "rows": 5}]:
            with self.assertRaises(ToolboxError):
                toolbox.client_frame(json.dumps(f))


if __name__ == "__main__":
    unittest.main()
