"""Restricted launcher client; deliberately has no generic user-addressable API."""
import copy
import json
import re
import time
from pathlib import Path
from urllib.parse import urlencode

import httpx

from toolbox_policy import AUDIENCE, CONFIG, MANAGED, SESSION, pod_template
from toolbox_store import ToolboxError


class KubeFailure(ToolboxError):
    pass


def require_stream_transport():
    try:
        from importlib.metadata import version
        from websockets.asyncio.client import connect
        if version("websockets").split(".", 1)[0] != "15" or not hasattr(connect, "process_redirect"):
            raise ImportError()
    except ImportError:
        raise ToolboxError(503, "Validated Kubernetes WebSocket transport (websockets 15.x) is unavailable.") from None


def admitted(pod, row, cfg):
    """Reject mutated identity, mounts, images, injected containers or runtime options."""
    meta = pod.get("metadata", {})
    labels = meta.get("labels", {})
    spec = copy.deepcopy(pod.get("spec", {}))
    expected = pod_template(row, cfg, row.created)
    if not (meta.get("namespace") == cfg.namespace and meta.get("name") == row.pod_name
            and labels.get(MANAGED) == "v1" and labels.get(SESSION) == row.id
            and isinstance(meta.get("uid"), str) and meta["uid"]
            and (not row.pod_uid or row.pod_uid == meta["uid"])
            and meta.get("annotations", {}).get(CONFIG) == expected["metadata"]["annotations"][CONFIG]):
        return False
    deadline = spec.get("activeDeadlineSeconds")
    if type(deadline) is not int or not (1 <= deadline <= expected["spec"]["activeDeadlineSeconds"]):
        return False
    spec["activeDeadlineSeconds"] = expected["spec"]["activeDeadlineSeconds"]
    # Strip only known, harmless apiserver defaults. Reject unknown admission changes.
    for key, value in (("dnsPolicy", "ClusterFirst"), ("schedulerName", "default-scheduler"),
                       ("serviceAccount", cfg.sandbox_sa), ("priority", 0), ("preemptionPolicy", "PreemptLowerPriority")):
        if spec.get(key) == value:
            spec.pop(key)
    if "nodeName" in spec:
        if row.node and spec["nodeName"] != row.node:
            return False
        spec.pop("nodeName")
    tolerations = spec.pop("tolerations", [])
    for t in tolerations:
        if t not in [{"key": k, "operator": "Exists", "effect": "NoExecute", "tolerationSeconds": 300}
                     for k in ("node.kubernetes.io/not-ready", "node.kubernetes.io/unreachable")]:
            return False
    for c in spec.get("containers", []):
        for key, value in (("terminationMessagePath", "/dev/termination-log"),
                           ("terminationMessagePolicy", "File")):
            if c.get(key) == value:
                c.pop(key)
        if "stdinOnce" not in c:
            c["stdinOnce"] = False
    return spec == expected["spec"]


def public_manifest(pod):
    m = pod["metadata"]
    return {"apiVersion": "v1", "kind": "Pod",
            "metadata": {k: m[k] for k in ("name", "namespace", "uid")},
            "spec": {k: pod["spec"][k] for k in ("serviceAccountName", "automountServiceAccountToken",
                                                  "securityContext", "activeDeadlineSeconds", "nodeSelector")},
            "status": {"phase": pod.get("status", {}).get("phase", "Pending")}}


class Controller:
    def __init__(self, cfg):
        self.cfg = cfg
        self.token = Path(cfg.data["controllerTokenFile"]).read_text().strip()
        if not self.token or len(self.token) > 32768 or re.search(r"\s", self.token):
            raise KubeFailure(503, "Launcher credential unavailable.")
        self.context = cfg.ssl_context()
        self.base = "/api/v1/namespaces/" + cfg.namespace
        self.client = httpx.Client(base_url=cfg.endpoint, verify=self.context, trust_env=False,
                                   follow_redirects=False, timeout=httpx.Timeout(4, connect=2),
                                   headers={"Authorization": "Bearer " + self.token})

    def __enter__(self):
        try:
            self.preflight()
            return self
        except Exception:
            self.close()
            raise

    def close(self):
        self.client.close()

    def __exit__(self, *_):
        self.close()

    def request(self, method, path, *, body=None, params=None):
        try:
            with self.client.stream(method, path, json=body, params=params) as resp:
                if not 200 <= resp.status_code < 300:
                    raise KubeFailure(resp.status_code, "Kubernetes rejected a restricted launcher operation.")
                data = bytearray()
                start = time.monotonic()
                for block in resp.iter_bytes(32768):
                    data.extend(block)
                    if len(data) > 2097152 or time.monotonic() - start > 6:
                        raise KubeFailure(502, "Kubernetes launcher response exceeded limits.")
                return json.loads(data)
        except (httpx.HTTPError, ValueError):
            raise KubeFailure(502, "Kubernetes launcher is unreachable or returned invalid data.") from None

    def preflight(self):
        ssr = self.request("POST", "/apis/authentication.k8s.io/v1/selfsubjectreviews", body={
            "apiVersion": "authentication.k8s.io/v1", "kind": "SelfSubjectReview", "spec": {}})
        ns = self.request("GET", self.base)["metadata"]
        quota = self.request("GET", self.base + "/resourcequotas/toolbox-capacity")
        pod_limit = quota.get("status", {}).get("hard", {}).get("pods", "")
        if (ssr.get("status", {}).get("userInfo", {}).get("username") != self.cfg.controller_user
                or ns.get("uid") != self.cfg.namespace_uid
                or not re.fullmatch(r"[1-9][0-9]?", str(pod_limit)) or int(pod_limit) > 32
                or ns.get("labels", {}).get("pod-security.kubernetes.io/enforce") != "restricted"):
            raise KubeFailure(403, "Restricted hosting namespace or launcher identity is not verified.")

    def pod(self, row):
        try:
            return self.request("GET", self.base + "/pods/" + row.pod_name)
        except KubeFailure as exc:
            if exc.status == 404:
                return None
            raise

    def create(self, row, now):
        return self.request("POST", self.base + "/pods", body=pod_template(row, self.cfg, now))

    def delete(self, name, uid):
        if not (re.fullmatch(r"tsbox-[0-9a-f]{32}", name) and uid):
            raise KubeFailure(409, "Refusing unbound toolbox deletion.")
        return self.request("DELETE", self.base + "/pods/" + name, body={
            "apiVersion": "v1", "kind": "DeleteOptions", "gracePeriodSeconds": 0, "preconditions": {"uid": uid}})

    def events(self, row):
        result = self.request("GET", self.base + "/events", params={
            "fieldSelector": "involvedObject.uid=" + row.pod_uid, "limit": 16})
        # Do not expose cluster-provided message text (registry, command, credential or tenant data).
        known = {"Scheduled": "Pod scheduled.", "Pulling": "Pulling the approved digest.",
                 "Pulled": "Image pulled.", "Created": "Toolbox container created.",
                 "Started": "Toolbox container started.", "FailedScheduling": "No permitted node could schedule this pod.",
                 "Failed": "Pod setup or image pull failed.", "BackOff": "Image or container backoff."}
        return [{"reason": e["reason"], "message": known[e["reason"]]} for e in result.get("items", [])
                if e.get("involvedObject", {}).get("uid") == row.pod_uid and e.get("reason") in known][-12:]

    def verify_pod_token(self, row, token):
        review = self.request("POST", "/apis/authentication.k8s.io/v1/tokenreviews", body={
            "apiVersion": "authentication.k8s.io/v1", "kind": "TokenReview",
            "spec": {"token": token, "audiences": [AUDIENCE]}}).get("status", {})
        user = review.get("user", {})
        extra = user.get("extra", {})
        if not (review.get("authenticated") is True and review.get("audiences") == [AUDIENCE]
                and user.get("username") == "system:serviceaccount:" + row.hosting + ":" + self.cfg.sandbox_sa
                and extra.get("authentication.kubernetes.io/pod-uid") == [row.pod_uid]
                and extra.get("authentication.kubernetes.io/pod-name") == [row.pod_name]):
            raise ToolboxError(403, "Session-bound token rejected.")

    def list_managed(self, cursor=None):
        params = {"labelSelector": MANAGED + "=v1", "limit": 32}
        if cursor:
            params["continue"] = cursor
        return self.request("GET", self.base + "/pods", params=params)

    def attach(self, row):
        # Kubernetes attach, not exec: the pinned interactive PID 1 survives disconnect.
        from websockets.asyncio.client import connect
        from websockets.exceptions import InvalidStatus

        class NoRedirect(connect):
            def process_redirect(self, exc):
                if isinstance(exc, InvalidStatus):
                    return exc
                return super().process_redirect(exc)

        query = urlencode({"container": "toolbox", "stdin": "true", "stdout": "true",
                           "stderr": "false", "tty": "true"})
        return NoRedirect("wss" + self.cfg.endpoint[5:] + self.base + "/pods/" + row.pod_name + "/attach?" + query,
                       ssl=self.context, proxy=None, additional_headers={"Authorization": "Bearer " + self.token},
                       subprotocols=["v4.channel.k8s.io"], compression=None, max_size=1048576,
                       max_queue=8, open_timeout=4, close_timeout=1)
