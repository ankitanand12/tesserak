"""Kubernetes-shaped read facade for session pods, not a URL or header forwarder."""
import re

from toolbox_policy import namespace_allowed
from toolbox_store import ToolboxError


RESOURCES = {"pods": ("v1", "Pod", ["po"]), "services": ("v1", "Service", ["svc"]),
             "deployments": ("apps/v1", "Deployment", ["deploy"])}
OBJECT = re.compile(r"[a-z0-9](?:[-a-z0-9.]{0,251}[a-z0-9])?\Z")
LIST = re.compile(r"(?P<group>api/v1|apis/apps/v1)/(?:namespaces/(?P<ns>[a-z0-9-]+)/)?"
                  r"(?P<res>pods|services|deployments)(?:/(?P<name>[a-z0-9.-]+))?\Z")


def discovery(path):
    group = {"name": "apps", "versions": [{"groupVersion": "apps/v1", "version": "v1"}],
             "preferredVersion": {"groupVersion": "apps/v1", "version": "v1"}}
    if path == "api":
        return {"apiVersion": "v1", "kind": "APIVersions", "versions": ["v1"], "serverAddressByClientCIDRs": []}
    if path == "apis":
        return {"apiVersion": "v1", "kind": "APIGroupList", "groups": [group]}
    if path == "apis/apps":
        return {"apiVersion": "v1", "kind": "APIGroup", **group}
    gv = {"api/v1": "v1", "apis/apps/v1": "apps/v1"}.get(path)
    if gv:
        return {"apiVersion": "v1", "kind": "APIResourceList", "groupVersion": gv, "resources": [
            {"name": name, "singularName": kind.lower(), "namespaced": True, "kind": kind,
             "verbs": ["get", "list"], "shortNames": aliases}
            for name, (version, kind, aliases) in RESOURCES.items() if version == gv]}


async def read_resource(access, row, cfg, path, query):
    static = discovery(path)
    if static:
        return static
    match = LIST.fullmatch(path)
    if not match:
        raise ToolboxError(403, "This terminal supports metadata reads of pods, services and deployments only.")
    ns, name, resource = match["ns"], match["name"], match["res"]
    gv, kind, _ = RESOURCES[resource]
    allowed = cfg.authorize(access)
    if ((match["group"] == "api/v1") != (gv == "v1")
            or ns and (not namespace_allowed(ns, row.hosting) or ns not in allowed)
            or not ns and (name or access.namespace is not None)
            or name and not OBJECT.fullmatch(name)):
        raise ToolboxError(403, "Resource or namespace is not authorized.")
    params = {}
    if set(query) - {"limit", "continue", "timeout"} or (name and set(query) - {"timeout"}):
        raise ToolboxError(403, "Unsupported toolbox query.")
    if "continue" in query:
        if not (1 <= len(query["continue"]) <= 4096):
            raise ToolboxError(400, "Invalid continuation.")
        params["continue"] = query["continue"]
    if not name:
        limit = query.get("limit", "100")
        if not re.fullmatch(r"[1-9][0-9]{0,2}", limit) or int(limit) > 500:
            raise ToolboxError(400, "Page limit must be 1–500.")
        params["limit"] = int(limit)
    # Construct only known paths from validated components. Never forward cookies,
    # auth, impersonation headers, user-selected Accept, proxy options or raw query strings.
    prefix = "/api/v1/" if gv == "v1" else "/apis/apps/v1/"
    path = prefix + ("namespaces/" + ns + "/" if ns else "") + resource + ("/" + name if name else "")
    data = await access.api_request("GET", path, params=params, metadata_only=True)

    def item(obj):
        meta = obj.get("metadata", {})
        if meta.get("namespace") not in allowed or (ns and meta.get("namespace") != ns):
            return None
        return {"apiVersion": gv, "kind": kind, "metadata": {
            k: meta[k] for k in ("name", "namespace", "uid", "resourceVersion", "creationTimestamp")
            if k in meta}}
    if name:
        obj = item(data)
        if not obj or obj["metadata"].get("name") != name:
            raise ToolboxError(403, "Upstream object identity mismatch.")
        return obj
    items = [result for obj in data.get("items", []) if (result := item(obj))]
    return {"apiVersion": gv, "kind": kind + "List", "metadata": {
        k: data["metadata"][k] for k in ("continue", "resourceVersion") if k in data.get("metadata", {})},
            "items": items}
