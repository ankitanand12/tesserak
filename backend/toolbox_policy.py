"""Versioned enrollment, catalog and admission contract for toolbox/v1."""
import base64
import hashlib
import json
import os
import re
import ssl
import time
from pathlib import Path
from urllib.parse import urlsplit

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey

from toolbox_store import ToolboxError


VERSION = "toolbox/v1"
AUDIENCE = "tesserak-toolbox-broker-v1"
MANAGED = "toolbox.tesserak.io/managed"
SESSION = "toolbox.tesserak.io/session"
CONFIG = "toolbox.tesserak.io/client-config"
REPORTS = {"admission", "networkIsolation", "noAmbientIdentity", "controllerRbac",
           "subjectRbac", "foregroundAndDetachedWriter", "revocationAndUidDelete", "imageReview"}
PROBES = {"restricted-pod", "broker-only-egress", "no-ambient-credentials",
          "foreground-writer-counted", "detached-writer-ignored"}
HEX = re.compile(r"[a-f0-9]{64}\Z")
DNS = re.compile(r"[a-z0-9](?:[-a-z0-9]{0,61}[a-z0-9])?\Z")
IMAGE = re.compile(r"(?P<repo>[a-z0-9]+(?:[.-][a-z0-9]+)+/(?:[a-z0-9]+(?:[._-][a-z0-9]+)*/)*[a-z0-9]+(?:[._-][a-z0-9]+)*)(?:@sha256:(?P<digest>[a-f0-9]{64})|:(?P<tag>[a-zA-Z0-9_][a-zA-Z0-9._-]{0,127}))\Z")
PRESETS = {"ubuntu": "Ubuntu utilities", "alpine": "Alpine utilities",
           "centos": "CentOS utilities", "netshoot": "Netshoot", "k9s": "K9s"}


def canonical(data):
    return json.dumps(data, sort_keys=True, separators=(",", ":"), ensure_ascii=True,
                      allow_nan=False).encode("ascii")


def check(condition, message="Invalid signed toolbox enrollment."):
    if not condition:
        raise ToolboxError(503, message)


def verify(public_key, message, signature):
    try:
        key = Ed25519PublicKey.from_public_bytes(base64.b64decode(public_key, validate=True))
        key.verify(base64.b64decode(signature, validate=True), canonical(message))
    except Exception:
        raise ToolboxError(403, "Invalid safety auditor signature.") from None


def dns(value):
    return isinstance(value, str) and bool(DNS.fullmatch(value))


def safe_ns(value):
    return dns(value) and value != "default" and not value.startswith(("kube-", "tesserak-"))


def origin(value):
    u = urlsplit(value)
    if not (u.scheme == "https" and u.hostname and u.netloc == u.hostname
            + ((":" + str(u.port)) if u.port is not None else "") and not (u.path or u.query or u.fragment)):
        raise ToolboxError(503, "Toolbox requires exact TLS origins.")
    return value


def namespace_allowed(target, hosting):
    return target == "default" or (safe_ns(target) and target != hosting)


class Enrollment:
    def __init__(self, data):
        self.data = data
        self.fingerprint = hashlib.sha256(canonical(data)).hexdigest()
        self.expires = data["expires"]
        check(type(self.expires) is int and type(data["issued"]) is int
              and 0 < self.expires - data["issued"] <= 7 * 86400)
        check(data["version"] == VERSION and set(data["evidence"]) == REPORTS
              and all(isinstance(v, str) and HEX.fullmatch(v) for v in data["evidence"].values()))
        self.cluster = data["clusterArn"]
        self.namespace = data["hostingNamespace"]
        self.namespace_uid = data["hostingNamespaceUid"]
        check(dns(self.namespace) and self.namespace.startswith("tesserak-")
              and isinstance(self.namespace_uid, str) and 0 < len(self.namespace_uid) <= 64)
        self.endpoint = origin(data["endpoint"])
        self.broker_origin = origin(data["brokerOrigin"])
        self.origins = {origin(o) for o in data["browserOrigins"]}
        self.subjects = data["subjects"]
        check(self.origins and all(isinstance(v, list) and v and
                                   all(namespace_allowed(n, self.namespace) for n in v)
                                   for v in self.subjects.values()))
        self.nodes = data["nodes"]
        check(isinstance(self.nodes, list) and all(len(n) <= 253 and all(dns(s) for s in n.split("."))
                                                  for n in self.nodes))
        self.sandbox_sa = data["sandboxServiceAccount"]
        self.controller_user = data["controllerUsername"]
        check(dns(self.sandbox_sa) and self.sandbox_sa != "default"
              and re.fullmatch(r"system:serviceaccount:[a-z0-9-]+:[a-z0-9-]+", self.controller_user)
              and self.controller_user.split(":")[2] != self.namespace)
        self.ca_pin = data["caSha256"]
        check(HEX.fullmatch(self.ca_pin) and Path(data["caFile"]).is_absolute()
              and Path(data["controllerTokenFile"]).is_absolute())
        check(len(base64.b64decode(data["runtimeAuditorKey"], validate=True)) == 32)
        self.images = {}
        self.aliases = {}
        self.presets = {}
        for item in data["images"]:
            image = item["digest"]
            parts = IMAGE.fullmatch(image)
            check(parts and parts["digest"] and item["platform"] in ("amd64", "arm64")
                  and item["shell"] in ("/bin/sh", "/bin/bash") and image not in self.images)
            self.images[image] = item
            for alias in [image, *item.get("references", [])]:
                ref = IMAGE.fullmatch(alias)
                check(ref and ref["repo"] == parts["repo"] and alias not in self.aliases
                      and (not ref["digest"] or alias == image))
                self.aliases[alias] = image
            preset = item.get("preset")
            if preset:
                check(preset in PRESETS and preset not in self.presets)
                self.presets[preset] = image
        check(self.images)

    def current(self):
        check(self.data["issued"] <= time.time() < self.expires, "Toolbox safety enrollment has expired.")

    def authorize(self, access):
        self.current()
        check(access.cluster_arn == self.cluster and access.endpoint == self.endpoint
              and access.ca_sha256 == self.ca_pin, "Controller and delegated cluster identity do not match.")
        permitted = self.subjects.get(access.subject, [])
        permitted = [n for n in permitted if access.namespace is None or n == access.namespace]
        if not permitted:
            raise ToolboxError(403, "This operator is not enrolled for a toolbox namespace.")
        return permitted

    def select(self, preset, image):
        result = self.presets.get(preset) if preset else self.aliases.get(image)
        if not result:
            raise ToolboxError(422, "Image or preset has no approved immutable toolbox build.")
        return result

    def ssl_context(self):
        pem = Path(self.data["caFile"]).read_text()
        der = ssl.PEM_cert_to_DER_cert(pem.strip())
        check(pem.count("BEGIN CERTIFICATE") == 1 and hashlib.sha256(der).hexdigest() == self.ca_pin,
              "Kubernetes certificate pin mismatch.")
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
        context.minimum_version = ssl.TLSVersion.TLSv1_2
        context.load_verify_locations(cadata=pem)
        return context


def enrollments():
    path = os.getenv("TESSERAK_TOOLBOX_ENROLLMENT_FILE")
    key = os.getenv("TESSERAK_TOOLBOX_ENROLLMENT_KEY")
    if not path or not key:
        return {}
    try:
        records = json.loads(Path(path).read_text())
        check(isinstance(records, list) and len(records) <= 128)
        result = {}
        for envelope in records:
            verify(key, envelope["enrollment"], envelope["signature"])
            config = Enrollment(envelope["enrollment"])
            check(config.cluster not in result)
            result[config.cluster] = config
        return result
    except Exception:
        raise ToolboxError(503, "Toolbox safety enrollment is invalid or unreadable.") from None


def preset_list(config=None):
    return [dict(id=k, label=v, image=config.presets.get(k) if config else None,
                 available=bool(config and k in config.presets),
                 reason=None if config and k in config.presets else "No reviewed, pinned build enrolled.")
            for k, v in PRESETS.items()]


def pod_template(row, cfg, now):
    item = cfg.images[row.image]
    account, region, cluster = row.scope
    path = f"/api/kubernetes/{account}/{region}/{cluster}/terminal/sessions/{row.id}/kube"
    kubeconfig = {"apiVersion": "v1", "kind": "Config", "current-context": "session",
                  "clusters": [{"name": "broker", "cluster": {"server": cfg.broker_origin + path}}],
                  "users": [{"name": "operator", "user": {"tokenFile": "/run/toolbox/token"}}],
                  "contexts": [{"name": "session", "context": {"cluster": "broker",
                                "user": "operator", "namespace": row.target}}]}
    selectors = {"kubernetes.io/os": "linux", "kubernetes.io/arch": item["platform"]}
    if row.node:
        selectors["kubernetes.io/hostname"] = row.node
    return {
        "apiVersion": "v1", "kind": "Pod",
        "metadata": {"name": row.pod_name, "namespace": cfg.namespace,
                     "labels": {MANAGED: "v1", SESSION: row.id},
                     "annotations": {CONFIG: canonical(kubeconfig).decode()}},
        "spec": {"automountServiceAccountToken": False, "serviceAccountName": cfg.sandbox_sa,
                 "enableServiceLinks": False, "restartPolicy": "Never", "terminationGracePeriodSeconds": 0,
                 "activeDeadlineSeconds": max(1, int(row.hard - now)), "nodeSelector": selectors,
                 "securityContext": {"runAsNonRoot": True, "runAsUser": 65532, "runAsGroup": 65532,
                                     "fsGroup": 65532, "seccompProfile": {"type": "RuntimeDefault"}},
                 "containers": [{"name": "toolbox", "image": row.image, "imagePullPolicy": "Always",
                                 "command": [item["shell"], "-i"], "tty": True, "stdin": True, "stdinOnce": False,
                                 "workingDir": "/home/toolbox", "env": [
                                     {"name": "HOME", "value": "/home/toolbox"},
                                     {"name": "TERM", "value": "xterm-256color"},
                                     {"name": "KUBECONFIG", "value": "/run/toolbox/config"}],
                                 "resources": {"requests": {"cpu": "50m", "memory": "64Mi", "ephemeral-storage": "64Mi"},
                                               "limits": {"cpu": "500m", "memory": "256Mi", "ephemeral-storage": "256Mi"}},
                                 "securityContext": {"privileged": False, "allowPrivilegeEscalation": False,
                                                     "readOnlyRootFilesystem": True, "capabilities": {"drop": ["ALL"]}},
                                 "volumeMounts": [{"name": "home", "mountPath": "/home/toolbox"},
                                                  {"name": "tmp", "mountPath": "/tmp"},
                                                  {"name": "identity", "mountPath": "/run/toolbox", "readOnly": True}]}],
                 "volumes": [{"name": "home", "emptyDir": {"sizeLimit": "64Mi"}},
                             {"name": "tmp", "emptyDir": {"sizeLimit": "64Mi"}},
                             {"name": "identity", "projected": {"defaultMode": 0o440, "sources": [
                                 {"serviceAccountToken": {"audience": AUDIENCE, "expirationSeconds": 600,
                                                          "path": "token"}},
                                 {"downwardAPI": {"items": [{"path": "config", "fieldRef": {"apiVersion": "v1",
                                     "fieldPath": "metadata.annotations['" + CONFIG + "']"}}]}}]}}]}}
