# Toolbox v1 — restricted, opt-in Kubernetes sessions

**Disabled by default.** No preset image, private auditor key, controller token, CNI enforcement,
auditor daemon or verified cluster enrollment ships with this repository. Signed evidence is an
integration contract with an **independent, administrator-operated** runtime auditor; it is not
proof that any particular cluster or public image is safe. Do not generate an enrollment until
the release gates below have actually passed on a disposable cluster. A merged PTY, a shell
wrapper, an environment flag or a browser event is not a trusted foreground-output observer.
Approved writes, unrestricted Kubernetes API access, watches and full K9s operation are not
supported. A session is an interactive shell with a small, read-only Kubernetes metadata API.

## Deployment and onboarding

Mount `toolbox.router` once in FastAPI (`app.include_router(router)`; the router owns its prefix).
Await `startup_toolbox()` after application database initialization, and `shutdown_toolbox()`
before DB shutdown in every worker's lifespan. For a FastAPI app using event handlers instead
of a lifespan, register `app.add_event_handler("startup", startup_toolbox)` and the corresponding
`"shutdown"` handler. PostgreSQL is required for launch; the reaper uses its own
`toolbox_sessions_v1` table, transaction locks, a unique owner+cluster slot and database clock.
Initialize using a schema-owner migration identity if the runtime cannot run table creation.
Requires the cluster-access integration, SQLAlchemy 2, cryptography, httpx (0.27/0.28) and
websockets 15.x. Enable an ASGI WebSocket implementation and cap inbound WS frames at 32 KiB.
Use trusted TLS termination, configure forwarded headers **only** from the trusted proxy, preserve
Host, Origin, Upgrade and `Sec-WebSocket-Protocol`; never log Authorization, subprotocols, ticket
responses, TokenReviews, request bodies, raw upstream errors or terminal content. The UI and WSS
must share an enrolled HTTPS origin. The pod broker must be reachable over TLS at a fixed origin
whose certificate the approved image trusts; do not allow insecure certificates or arbitrary proxy
destinations. Limit request rates/concurrency at ingress for broker, safety evidence and WS upgrades.

1. Establish the exact verified principal and scoped, unique EKS operator-role binding in
   `cluster_access` (not a connector or unverified email header). Match the EKS ARN, endpoint
   and CA DER fingerprint across both enrollments. No AWS credentials enter the pod.
2. Use a dedicated managed hosting namespace (`tesserak-*`), PSA `restricted` enforcement
   and a reconciled `ResourceQuota` named `toolbox-capacity` with hard `pods` between 1 and 32.
   Apply strict CNI ingress/egress enforcement **before pod startup**: default deny, only the
   broker address/port and narrowly required DNS. Block IMDS, pod/node metadata and arbitrary
   services/Internet. Verify against the actual EKS CNI/address family, not only YAML.
   No IRSA or EKS Pod Identity associations, injected sidecars, image-pull environment credentials,
   host mounts, host networking, host namespaces or service-account RBAC on the sandbox identity.
3. Use a distinct, rotating, short-lived controller SA credential outside the hosting namespace.
   Its Kubernetes authorization is limited to `get` on the exact hosting namespace/quota;
   create `selfsubjectreviews` and `tokenreviews`; namespaced create/get/list/delete toolbox pods,
   get `pods/attach` for the WebSocket upgrade, and list namespaced pod events. Never bind exec,
   pod proxy, secrets, RBAC modification or token minting. Kubernetes RBAC alone cannot constrain
   `create pods` by label/spec: **enforce admission** on the exact pod template, names and SA,
   including projected-token audience; deny arbitrary pods, runtime mutations, ephemeral
   containers and other principals' creation/deletion/attach in this namespace. Do not install
   the auditor or its signing credentials in any operator-accessible container.
4. Validate reviewed digest, architecture, tool versions, provenance/licenses, vulnerabilities,
   shell/PTY/non-root operation, network restrictions, subject RBAC, RBAC denial after revocation,
   UID-guarded delete, reconnect, foreground writer attribution and detached/background output.
   An independent trust domain must attribute actual foreground output despite shell job control,
   background FD sharing, observer disconnect and hostile output; raw PTY data must not be used.
   Run tests through the deployed browser tunnel as well. If these conditions cannot be proved,
   **do not enroll**. Writes must remain disabled even for a broad underlying role.
5. Set `TESSERAK_TOOLBOX_ENROLLMENT_FILE` to an administrator-managed JSON file and
   `TESSERAK_TOOLBOX_ENROLLMENT_KEY` to base64 raw Ed25519 **public** key bytes. Files referenced
   by this configuration must be read-only for the application; rotate tokens with bounded
   lifetime. Never store private keys or tokens in the enrollment or repository. A configuration
   change invalidates active sessions; leave the old cluster's cleanup access in place until
   its pods are confirmed gone. Enablement after previously disabled startup requires restart.

File shape (placeholders, deliberately not deployable). `issued` and `expires` are Unix seconds,
maximum seven days apart. Each evidence value is the lowercase 64-hex digest of an independently
retained audit report. Subject keys are `cluster_access`'s stable verified `subject` hashes.
Use a public registry reference, a previously resolved immutable digest, and only reviewed
aliases in the same repository; tags are never resolved by the browser or pulled unpinned.

```json
[{"enrollment":{
  "version":"toolbox/v1","issued":0,"expires":0,
  "clusterArn":"arn:aws:eks:REGION:ACCOUNT:cluster/NAME","endpoint":"https://EXACT-EKS-HOST",
  "caSha256":"CA-DER-SHA256","caFile":"/admin-mount/cluster-ca.pem",
  "controllerTokenFile":"/admin-mount/projected-controller-token",
  "controllerUsername":"system:serviceaccount:launcher-system:toolbox-controller",
  "hostingNamespace":"tesserak-toolboxes","hostingNamespaceUid":"K8S-NAMESPACE-UID",
  "sandboxServiceAccount":"toolbox-no-rbac","brokerOrigin":"https://broker.example.org",
  "browserOrigins":["https://platform.example.org"],"subjects":{"SUBJECT-HASH":["app-dev"]},
  "nodes":[],"runtimeAuditorKey":"BASE64-32-BYTE-ED25519-PUBLIC-KEY",
  "evidence":{"admission":"HASH","networkIsolation":"HASH","noAmbientIdentity":"HASH",
    "controllerRbac":"HASH","subjectRbac":"HASH","foregroundAndDetachedWriter":"HASH",
    "revocationAndUidDelete":"HASH","imageReview":"HASH"},
  "images":[{"preset":"ubuntu","digest":"registry.example.org/org/tools@sha256:DIGEST",
    "references":["registry.example.org/org/tools:reviewed"],"platform":"amd64","shell":"/bin/sh"}]
},"signature":"BASE64-ED25519-SIGNATURE"}]
```

Sign the bytes returned by `toolbox_policy.canonical(enrollment)` (ASCII JSON, sorted keys, compact
separators, no NaN). Node names and target namespaces are bounded allowlists. Preset IDs:
`ubuntu`, `alpine`, `centos`, `netshoot`, `k9s`. Images without a preset can still be selected
by their approved exact reference; unavailable presets have no implicit fallback.

## HTTP and WebSocket contracts

Prefix `/api/kubernetes/{account_id}/{region}/{cluster_name}/terminal`. All operator HTTP routes
require the verified scoped bearer identity. A GET never launches or extends a session.

| Route | Request / result |
|---|---|
| `GET /options` | `{enabled,reason,presets:[{id,label,image,available,reason}],namespaces:[string],nodes:[string],accessLevel:"read"\|null,idleSeconds:300,hostingNamespace,activeSession:Session\|null}`. Unenrolled/invalid clusters have disabled options. |
| `POST /sessions` | `{preset:"ubuntu",namespace:"app-dev",node:null}` **or** `{image:"approved-reference",namespace:"app-dev"}`. Exactly one selection. Returns `Session`; same active config returns same ID. Conflicts/cleanup pending: 409. Invalid image: 422; unauthorized namespace/node: 403. No end/replace without explicit delete. |
| `GET /sessions/{id}` | Returns the owner's `Session` snapshot without issuing a ticket. |
| `DELETE /sessions/{id}` | No body. Returns `Session` with revoked credentials/tickets and pending cleanup until absence of the old UID is observed. |
| `POST /sessions/{id}/ticket` | No body. Enrolled `Origin` required. Returns `{ticket:"OPAQUE",expiresIn:20}` (`no-store`). New ticket invalidates previous unused ticket. |
| `WSS /sessions/{id}/attach` | `new WebSocket(url, ['tesserak.terminal.v1','ticket.'+ticket])`; no query or bearer token in URL. Server selects `tesserak.terminal.v1`. Only one connection at a time; refresh needs a fresh ticket. |

`Session` fields: `id,status,namespace,node,image,podName,podUid,hostingNamespace,accessLevel,
idleDeadline,hardDeadline,cleanupPending,reason,events:[{reason,message}],manifest`. Timestamps
are ISO UTC. `image` is immutable. `node`, `podUid`, `reason`, `manifest` may be null; manifest
is a **redacted projection**, not reusable YAML. Status is `starting|ready|disconnected|expired|
failed|ended`. Scope and session ID are not credentials.

Client UTF-8 JSON text frames `{"type":"input","data":"..."}` (1–8192 bytes) and
`{"type":"resize","cols":80,"rows":24}` (integers 1–500). Server frames:
`{"type":"output","data":"..."}`, `{"type":"status","status":"ready","idleDeadline":"ISO UTC"}`,
`{"type":"error","message":"..."}`. UTF-8 decoder preserves multibyte boundaries; Ctrl-C is
terminal input. Kubernetes `v4.channel.k8s.io` **attach** targets only the owned `toolbox`
container and persists its existing shell across browser disconnect. No host shell or
application-pod exec. Browser input should never be auto-generated from a bookmark.

## Runtime auditor and read broker

The independent auditor must sign `POST /sessions/{id}/evidence` with `X-Toolbox-Signature`
(base64 Ed25519 over `canonical(body)`). Payload:
`{version:"toolbox/v1",type:"verified"|"foreground-output",clusterArn,podUid,session,sequence,
observed,digest,enrollment}`. `sequence` is a strictly increasing positive integer; `observed`
is Unix seconds no more than 5 seconds old, not in the future; `enrollment` is SHA-256 of
canonical enrollment bytes. `verified` also requires exactly these actual probe results:
`probes:["restricted-pod","broker-only-egress","no-ambient-credentials",
"foreground-writer-counted","detached-writer-ignored"]`. A new pod **cannot** attach or use
the broker until independent UID-/digest-bound safety verification and Kubernetes readiness.
Foreground events renew to their **observation time**, never to a later callback receipt time.
Do not treat stream bytes, PTY polls, prompts or shell-provided markers as signed evidence.

The pod's projected, audience-specific Kubernetes token (requested TTL 600s) is not valid as
a launcher credential. Every `GET /sessions/{id}/kube/{selectedPath}` performs TokenReview
for `tesserak-toolbox-broker-v1`, matches the exact pod name/UID and sandbox SA, revalidates
the recorded subject and live enrollment, enforces the session deadline, and post-checks
revocation before release. Kubernetes-shaped discovery and namespaced get/list of pods, services
and deployments are the entire supported surface; lists with `-A` require upstream all-namespace
RBAC **and** filter output to the subject's allowed namespaces. Only safe metadata is exposed.
No arbitrary API proxy, impersonation, Secret access or mutation; API access is independently
revoked even if the pod or its projected token physically outlives the session.

`kubectl get po -A` resolves the advertised short name `po` and issues an actual cluster-scoped
`GET /api/v1/pods` under the enrolled operator role. The broker does not simulate success by
looping over namespaces: if the upstream cluster denies `list pods` at cluster scope, the
operator receives `403 Forbidden`. A namespace-scoped Tesserak binding denies `-A` before
contacting Kubernetes. Even an allowed cluster-wide response projects **only metadata in the
signed subject's namespace allowlist**, never native pod spec/status or unrestricted inventory.
For unambiguous output, use `kubectl get po -A -o custom-columns='NAMESPACE:.metadata.namespace,NAME:.metadata.name'`.
Native status columns and the watch/stream/resource set required for full K9s are unavailable.
No scale subresource, PATCH, PUT or write enrollment field is currently supported.

## Expiry, recovery and release status

Idle deadline: 300s since creation, accepted input or independently signed foreground output.
Reconnect, resize, server status, healthchecks, unsigned/background output do not renew it.
Separate lifetime cap: earliest of 3600s, original verified auth expiration and signed enrollment
expiration. Pod gets an independent `activeDeadlineSeconds`; startup/attestation times out at
120s. Reaper loops every 0.5s, considers up to 32 rows per pass with `SKIP LOCKED`, reconciles
starting/cleanup every ≥1s and running sessions every ≥4s; orphan scan processes a 32-pod page
per cluster every ≥30s. Physical deletion is **eventual**, not a 300s real-time guarantee under
partition/load. Every broker call/stream gate also checks absolute deadlines in PostgreSQL.
Cleanup remains pending until deletion/absence of the exact old UID is confirmed; no deletion
by name alone. If trust, quota, PSA, namespace UID or controller credentials become unavailable,
restore enrollment/isolation and investigate pending cleanup; never bypass the guards. Restarted
workers resume persisted reservations. Keep the reaper deployed and monitor warnings.

Tests use isolated fixtures: `cd backend && python3 -m unittest -q test_toolbox`. They do not
validate a deployed auditor, CNI, real EKS/RBAC, PostgreSQL concurrency, real PTY/K9s,
release-image provenance, production proxy upgrade or observed physical pod deletion.
