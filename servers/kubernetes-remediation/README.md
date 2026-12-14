# Kubernetes Remediation MCP Server

An MCP server that lets HolmesGPT **diagnose and act** on a cluster beyond what
the agent pod's own limited RBAC allows — read files/processes it can't reach,
run diagnostic pods, and remediate (mutate) the cluster. It runs as a pod inside
the cluster and relies on its ServiceAccount's RBAC for resource-level
restrictions.

## Design principles

1. **Diagnose *and* act** beyond the agent pod's RBAC.
2. **Approval legibility through tool separation.** Each tool is *either* always
   auto-approved *or* always approval-gated. The model never guesses — the split
   is encoded in the tool set, not in hidden per-command logic.
3. **Plug-and-play.** Sensible default image/command/path allowlists ship in the
   box; enabling the addon works with zero further config.
4. **Safe by construction.** Nothing mutates without a human; reads can't touch
   secret mounts; RBAC is least-privilege (no `cluster-admin`); ingress is locked
   to HolmesGPT.

### Responsibility split

All **policy** lives here in the server: the command/image/path allowlists, the
arbitrary-command toggle, the hard verb allowlist, and the flag blocklist.
HolmesGPT only maps **tool name → approval** (`approval_required_tools`) and
carries the LLM instructions. The agent core stays free of command-parsing logic.

## Tool taxonomy

### Auto-approved tools (read-only / data-gathering — never prompt)

| Tool | What it does | Enforced by |
|------|--------------|-------------|
| `read_file_from_container` | Read a single file from inside a running container (`kubectl exec -- cat`). | Path allow/deny policy with in-container symlink resolution — secret/token mounts, credential directories/files and the `/proc`, `/sys`, `/dev` pseudo-filesystems are always denied; a path that cannot be canonicalized is refused. See [File-read path policy](#file-read-path-policy). |
| `run_preapproved_kubectl_exec_command` | Run a read-only diagnostic binary (`ps`/`top`/`df`/`ls`/`netstat`/`ss`/`nvidia-smi`/`dmesg`) inside a container. The caller passes `pod`, `namespace`, optional `container`, and `command` as a list; the server builds `kubectl exec ... -- <command>` itself. | Binary allowlist (`command[0]`, exact) plus a per-binary argument policy: `ps` may not display process environments; `nvidia-smi` and `dmesg` accept only allowlisted read-only arguments (see [Exec argument allowlists](#exec-argument-allowlists)). |
| `run_preapproved_diagnostic_image` | Launch a short-lived, hardened pod (no SA token, no privilege escalation, memory-capped, not host-networked) from a pre-approved troubleshooting image, capture output, auto-delete. | Image allowlist (repo match → pinned tag) **and a target policy** — see [Diagnostic-pod target policy](#diagnostic-pod-target-policy). |
| `run_gpu_node_diagnostics` | Run one or more **named** GPU/driver checks (single pod for all of them) on a specific node: `overview`, `details`, `throttling`, `utilization_samples`, `ecc`, `page_retirement`, `row_remapper`, `compute_processes`, `nvlink_status`, `kernel_gpu_errors`, `kernel_log_journal`, `driver_info`, `pci`, `pci_link`, `fabric_manager`, `fabric_manager_log`, `kubelet_journal`, `containerd_journal`, `crictl`, `ib`, `gpu_device_holders`, `process_info`, plus opt-in `dcgm_*`. The pod is pinned to the node and runs the **node's own binaries** through the host filesystem (mounted read-only at `/host`) — no custom image is involved beyond a shell (busybox); `nvidia-smi` is resolved from the host PATH or the GPU Operator's containerized-driver root. | Check-name catalog — every command string is server-owned; the caller picks only the node, check names, and strictly validated `pid`/`pci_bus_id`/`dcgm_diag_level` scalars. See [GPU node diagnostics](#gpu-node-diagnostics). |
| `get_remediation_mcp_config` | Return the live effective policy for debugging. | — |

`run_preapproved_kubectl_exec_command` deliberately excludes `cat` (use
`read_file_from_container`) and `env` (leaks secrets). Because the pod/namespace
and the in-container command are separate parameters and the server owns the
`kubectl exec ... --` boundary, a caller cannot smuggle a second command or a
fake separator into the invocation.

The binary allowlist alone does not bound what `ps` reads: procps prints every
process's environment (env-injected Secrets) with the BSD `e` flag, in any
spelling (`ps auxe`, `ps -p 1 e`, `ps -o args e`), and also re-parses single-dash
options as BSD when one of them fails to parse (`ps -uxe`, `ps -ef -jx`). The
server therefore applies a `ps` argument policy before executing: the BSD `e`
flag is refused, unrecognised options are refused (fail closed), and `-e` may
not be combined with user/group/session/tty selectors whose lookup can fail
inside the container. Plain forms such as `ps aux`, `ps -ef`,
`ps -eo pid,user,etime,args` and `ps -p <pid> -o args` work unchanged; a refusal
names the reason and points to `run_kubectl_command` (human approval). `ps`
output still shows process command lines, so secrets passed as CLI arguments
remain visible — that is an accepted residual (see the design notes).

### Exec argument allowlists

`KUBECTL_PREAPPROVED_EXEC_ARGV_ALLOWLISTS` maps each binary to a regex its
argv must fully match; nothing is built into the image. The shipped
`deployment.yaml` and the Holmes chart set these forms, so
`nvidia-smi -r`/`--gpu-reset`/`-pm`/`-pl`, `nvidia-smi nvlink --reset` and
`dmesg -C`/`-c` never run without approval:

| Binary | Allowed forms |
|--------|---------------|
| `nvidia-smi` | no arguments, `-L`, `-q [-d SECTIONS] [-i N]`, `--query-*=FIELDS --format=csv[,noheader][,nounits] [-i N]`, `nvlink -s\|-e [-i N]`, `topo -m` |
| `dmesg` | any combination of `-T`, `-k`, `-r`, `-s SIZE`, `--level=LEVELS` (`-r` and `-s` also work with BusyBox `dmesg`) |

### Approval-gated fallback (always prompts a human)

| Tool | What it does | Gated by |
|------|--------------|----------|
| `run_kubectl_command` | Catch-all for everything not pre-approved: all mutations, arbitrary exec, non-allowlisted images via `kubectl run`, etc. | HolmesGPT `approval_required_tools` **plus** the server guards below. |

Server guards on `run_kubectl_command` (defense in depth, independent of approval):

- **Hard verb allowlist** (`KUBECTL_ALLOWED_COMMANDS`).
- **Flag blocklist**: a built-in, non-removable set covering every kubectl
  connection, TLS, credential, identity and context override in every spelling
  (`--server`/`-s`, `--proxy-url`, `--insecure-skip-tls-verify`,
  `--certificate-authority`, `--tls-server-name`, `--token`,
  `--client-certificate`/`--client-key`, `--username`/`--password`,
  `--as`/`--as-group`/`--as-uid`/`--as-user-extra`, `--kubeconfig`, `--context`,
  `--cluster`, `--user`, `--kuberc`, `--overrides`, `--profile`,
  `--profile-output`, `--cache-dir`), plus anything in `KUBECTL_DANGEROUS_FLAGS`
  (additive). Matching is pflag-aware: `--flag=value`, `--flag value`, glued
  short values (`-shttps://…`) and boolean clusters (`-is https://…`) are all
  recognised. Flags after a bare `--` belong to the in-container command and are
  not kubectl flags.
- **Shell-metacharacter rejection** (`; | & $ \` \ ' " ` and newlines); `shell=False`.
- **Timeout** (`KUBECTL_TIMEOUT`).
- **`KUBECTL_ALLOW_ARBITRARY_COMMANDS`**: when `false`, this tool is disabled —
  a fully locked-down mode where only the auto-approved tools function.

### Tool → approval summary

| Tool | Mutating | Approval | Enforced where |
|------|----------|----------|----------------|
| `read_file_from_container` | No | Auto | server path policy ([details](#file-read-path-policy)) |
| `run_preapproved_kubectl_exec_command` | No | Auto | server binary allowlist |
| `run_preapproved_diagnostic_image` | No (data-gathering pod) | Auto | server image allowlist + target policy + egress NetworkPolicy |
| `run_gpu_node_diagnostics` | No (data-gathering pod, no host access) | Auto | server check catalog (server-owned commands) |
| `get_remediation_mcp_config` | No | Auto | — |
| `run_kubectl_command` | Yes | **Human approval** | HolmesGPT `approval_required_tools` + server guards |

## Configuration

| Variable | Default | Purpose |
|----------|---------|---------|
| `KUBECTL_ALLOWED_COMMANDS` | `edit,patch,delete,scale,rollout,cordon,uncordon,drain,taint,label,annotate,run,exec` | Hard verb allowlist for `run_kubectl_command` |
| `KUBECTL_DANGEROUS_FLAGS` | *(empty)* | **Additional** blocked flags for `run_kubectl_command`, on top of the built-in non-removable set (server/proxy, TLS, credentials, impersonation, kubeconfig/context/kuberc, `--overrides`, profiling/cache paths) |
| `KUBECTL_PREAPPROVED_EXEC_BINARIES` | `ps,top,df,ls,netstat,ss` | `run_preapproved_kubectl_exec_command` binary allowlist (bare names, no patterns) |
| `KUBECTL_PREAPPROVED_EXEC_DISABLED_BINARIES` | *(empty)* | binaries removed from `KUBECTL_PREAPPROVED_EXEC_BINARIES`, e.g. `nvidia-smi,dmesg` |
| `KUBECTL_PREAPPROVED_EXEC_ARGV_ALLOWLISTS` | `{}` (`deployment.yaml` sets `nvidia-smi` and `dmesg`) | JSON map of binary to argv regex, e.g. `{"ethtool": " -S [a-z0-9]+"}`; the regex must fully match the arguments, each preceded by a space; it pre-approves the binary |
| `KUBECTL_DIAGNOSTIC_IMAGES` | `nicolaka/netshoot:v0.13,busybox:1.37.0,curlimages/curl:8.11.1` | `run_preapproved_diagnostic_image` allowlist |
| `KUBECTL_DIAGNOSTIC_TARGET_POLICY_ENABLED` | `true` | master switch for the diagnostic target policy; `false` disables **all** target checks (see warning below) |
| `KUBECTL_DIAGNOSTIC_ALLOW_EXTERNAL_TARGETS` | `false` | allow diagnostic probes to target hosts outside the cluster |
| `KUBECTL_DIAGNOSTIC_INTERNAL_DNS_SUFFIXES` | `.svc,.svc.cluster.local,.cluster.local` | DNS suffixes counted as cluster-internal |
| `KUBECTL_FILE_READ_ALLOWED_PATHS` | `/app,/config,/data,/etc,/home,/opt,/srv,/tmp,/usr,/var/lib,/var/log,/var/tmp,/var/www,/workspace` | `read_file_from_container` allow roots (explicit; `/` is accepted but logs a warning) |
| `KUBECTL_FILE_READ_DENIED_PATHS` | `/var/run/secrets/,/run/secrets/,/var/run/secrets/kubernetes.io/serviceaccount/` | operator denylist, applied on top of the built-in hard-denied roots/patterns |
| `KUBECTL_FILE_READ_REQUIRE_CANONICALIZATION` | `true` | refuse a read when the path cannot be resolved with `readlink -f` inside the container; `false` restores the pre-1.4.0 fail-open |
| `KUBECTL_ALLOW_ARBITRARY_COMMANDS` | `true` | enable the approval-gated fallback |
| `KUBECTL_TIMEOUT` | `60` | per-command timeout (s) |
| `LOG_LEVEL` | `INFO` | logging |
| `MCP_AUTH_TOKEN` | *(required)* | bearer token required on every HTTP-transport request; the server exits without one |
| `MCP_AUTH_DISABLED` | `false` | `true` serves the HTTP transport without a token when none is set (local testing only) |
| `GPU_DIAG_ENABLED` | `false` | **opt-in**: enable the GPU node diagnostics tool (it launches privileged host-mount pods) |
| `DCGM_ENABLED` | `false` | **opt-in**: enable the `dcgm_*` checks — when enabled, `dcgmi` (with its `nv-hostengine` service) is assumed installed on the host and runs via `chroot /host` like every other check |
| `GPU_DIAG_DCGM_MAX_DIAG_LEVEL` | `1` | highest `dcgmi diag -r <level>` allowed (levels 2–3 run long; 3 stress-tests the GPU) |
| `GPU_DIAG_NVIDIA_SMI_PATH` | *(unset)* | optional absolute host path of `nvidia-smi`, tried before the built-in search (host PATH → `/run/nvidia/driver` → `/home/kubernetes/bin/nvidia`) — for custom install locations |
| `GPU_DIAG_DCGMI_PATH` | *(unset)* | optional absolute host path of `dcgmi`, tried before the host PATH |
| `GPU_DIAG_NAMESPACE` | `default` | namespace the GPU diagnostic pods run in (the Helm chart sets the release namespace) |
| `GPU_DIAG_TIMEOUT` | `300` | per-check timeout (s) — covers image pull and `dcgmi diag` runtime |

The diagnostic image allowlist matches on the **repository**; the server runs the
pinned tag from the allowlist, so callers can just name the repo
(`run_preapproved_diagnostic_image(image="nicolaka/netshoot", ...)`).

## File-read path policy

`read_file_from_container` is auto-approved and runs with cluster-wide
`pods/exec`, so the path policy is the only thing standing between a
prompt-injected investigation and every file in every container (ROB-973).
The policy is applied in this order, and denial always wins:

1. **Hard-denied roots** (not configurable): `/proc`, `/sys`, `/dev`,
   `/var/run/secrets`, `/run/secrets`, `/var/secrets`, `/etc/secrets`,
   `/secrets`, `/vault/secrets`, `/etc/kubernetes/pki`, `/etc/ssl/private`,
   `/etc/shadow`, `/etc/gshadow` (and their `-` backups).
2. **Hard-denied credential patterns** (not configurable), matched
   case-insensitively against path segments at any depth: `.aws`, `.azure`,
   `.config/gcloud`, `.kube`, `.ssh`, `.docker`, `.gnupg`, `.oci`, `.boto`,
   `.netrc`, `.git-credentials`, `.npmrc`, `.pypirc`, `.pgpass`, `.my.cnf`,
   `.terraformrc`, `.terraform.d/credentials*`, `.vault-token`, `.env`,
   `.env.*`, `*credentials*`, `*.pem`, `*.key`, `*.p12`, `*.pfx`, `*.jks`,
   `*.keystore`, `*.kubeconfig`, `kubeconfig`, `id_rsa*`, `id_dsa*`,
   `id_ecdsa*`, `id_ed25519*`. Public CA bundles named `*.pem` are a known
   false positive — use `run_kubectl_command` (approval) for those.
3. **Operator denylist** (`KUBECTL_FILE_READ_DENIED_PATHS`).
4. **Allow roots** (`KUBECTL_FILE_READ_ALLOWED_PATHS`): the path must be under
   one of them. The default is an explicit list of application/config/log
   locations; `/root`, `/mnt`, `/run` and the binary directories are not in
   it. Widen per environment as needed.

The literal path is checked first (a literally-denied path never reaches the
cluster). The path is then resolved **inside the container** with
`readlink -f`, the canonical target is checked against the same rules, and
`cat` runs on the canonical target — so a symlink swapped between the two
calls cannot redirect the read. If resolution fails (the image has no
`readlink`, the exec fails, the output is empty or relative) the read is
**refused** with the underlying error; the approval-gated `run_kubectl_command`
remains available for such images. `KUBECTL_FILE_READ_REQUIRE_CANONICALIZATION=false`
restores the previous fail-open behaviour and logs a warning at startup.

`get_remediation_mcp_config` reports the effective allow roots, operator
denylist, hard-denied roots/patterns and the canonicalization mode.

## GPU node diagnostics

`run_gpu_node_diagnostics` (auto-approved) launches a short-lived pod
**pinned to the target node** (via `spec.nodeName`, so a cordoned node can
still be diagnosed; a blanket toleration keeps GPU-node taints from evicting
it), labeled `robusta.dev/diagnostic-pod: "true"` like the other diagnostic
pods, with no ServiceAccount token, and auto-deleted afterwards.

**Everything runs on the host filesystem, using the node's own binaries** — no
custom or GPU-specific image. The pod (stock busybox: it only supplies a
shell) is privileged with `hostPID` and the host root mounted **read-only** at
`/host`, the same shape as `kubectl debug node/`. `nvidia-smi` is resolved
from the host PATH, falling back to `/run/nvidia/driver` for GPU Operator
clusters that run the containerized driver; `dmesg`, `journalctl`, `lspci`,
`modinfo`, `systemctl`, `crictl` and `ibstat` run via `chroot /host` too, and
`ethtool` additionally enters the host network namespace (`nsenter -t 1 -n`)
to read the InfiniBand HCA counters.

The caller selects checks **by name** (several per call — they all run in the
same pod, one `===== <check> =====` section per check in the output). The
catalog covers the nvidia-smi surface (driver/temperature/power overview,
throttle reasons, ECC counts, retired pages / row remapping,
GPU-memory-holding processes, ~30s utilization sampling, NVLink link state)
and the host side (dmesg XID/NVRM errors, kernel journal, loaded-vs-on-disk-vs-running
driver version — the "Driver/library version mismatch" triple check — PCIe
presence and link state, fabric-manager status and log, kubelet and containerd
journals, `crictl` containers and images, InfiniBand `ibstat` and HCA
counters, `/dev/nvidia*` holders, per-process inspection).

The optional `dcgm_*` checks (`DCGM_ENABLED=true`, off by default) follow the
same principle: `dcgmi` runs from the host via `chroot /host` like everything
else. Enabling DCGM asserts that the host has `dcgmi` installed (with its
`nv-hostengine` service running); if it doesn't, dcgmi's own error is returned
verbatim.

The tool stays auto-approvable because the check catalog bounds what a caller
(or prompt-injected content steering the caller) can do: trigger the fixed
read-only checks, never compose a command. Every command string is a
server-owned constant; the only caller-supplied values that reach one are a
numeric `pid`, a `[0-9a-fA-F:.]`-validated PCI bus id, and a bounds-checked
`dcgmi diag` level. The accepted residual exposure is what the checks print —
notably `process_info`/host process state, where secrets passed as process CLI
args can appear. The tool is **off by default** — operators opt in with
`GPU_DIAG_ENABLED=true`.

## Diagnostic-pod target policy

`run_preapproved_diagnostic_image` is auto-approved and the allowlisted images
are network-probing tools (`curl`, `dig`, `wget`, `tcpdump`). The image allowlist
constrains *what runs*; it says nothing about *where the probe points*. Shell-char
rejection does not help either — `:` `/` `.` `?` `=` are all legal characters, so
a URL passes it untouched. Without a target policy, prompt-injected agent output
could aim an auto-approved probe at the cloud metadata service and read instance
credentials back, or POST cluster data to an external collector (ROB-910).

Two independent layers now constrain the target.

**1. Server-side argument checks** (`validate_diagnostic_command`), before
anything executes:

- **Always refused, not operator-configurable:** cloud metadata and
  link-local/loopback destinations — `169.254.0.0/16` (AWS/Azure/OpenStack IMDS,
  ECS task metadata), `127.0.0.0/8`, `0.0.0.0/8`, `100.100.100.200` (Alibaba),
  `192.0.0.192` (Oracle), `::1`, `fe80::/10`, `fd00:ec2::254`, and the metadata
  hostnames (`metadata.google.internal`, `metadata.goog`, `metadata`,
  `instance-data`). Recognised in **every IPv4 spelling** `inet_aton` accepts, so
  `http://2852039166/`, `http://0xA9FEA9FE/`, `http://0251.0376.0251.0376/` and
  `http://[::ffff:169.254.169.254]/` are all caught. URL userinfo is stripped
  first, so `http://harmless.example.com@169.254.169.254/` is judged on the real
  host.
- **Refused unless the operator opts in:** any target outside the cluster
  (`KUBECTL_DIAGNOSTIC_ALLOW_EXTERNAL_TARGETS=false` by default). This is what
  stops outbound exfiltration. Every token is inspected, not just the URL, so a
  proxy flag (`-x http://collector`, `--proxy=socks5://collector`) and `dig`'s
  `@server` syntax are covered — those change where the connection really goes.
- **Refused always:** explicit redirect-following (`curl -L`, `--location`,
  `--location-trusted`, and bundled forms like `-fsSL`), because a 302 lets the
  responding server pick the final target.

Cluster-internal means a bare service name, a name under a configured suffix
(`.svc`, `.cluster.local`), or a private (RFC1918) address. Namespace-qualified
shortcuts like `kubernetes.default` are **not** recognised — by shape they are
indistinguishable from `evil.com` — so use the FQDN
(`kubernetes.default.svc.cluster.local`). Refusals name the rule and the fix.

**2. An egress NetworkPolicy** — `diagnostic-pod-networkpolicy.yaml`. The server
labels every diagnostic pod `robusta.dev/diagnostic-pod: "true"` and pins
`hostNetwork: false` (a host-networked pod is exempt from NetworkPolicy). The
policy allows cluster DNS and RFC1918 egress only, so metadata/link-local is
denied by the CNI regardless of what was requested.

**Both layers are needed.** Argument checks cannot see a DNS name that only
resolves to a metadata address *inside* the pod (e.g. wildcard DNS like
`169.254.169.254.nip.io`), nor `wget`'s follow-redirects-by-default behaviour,
which has no flag to key on. Those cases run, and the NetworkPolicy is what
contains them. Conversely the NetworkPolicy is namespaced and inert on CNIs that
do not enforce it, and it cannot give the agent a legible reason to correct
itself. Layer 1 produces an actionable refusal; layer 2 produces containment that
does not depend on parsing.

When a probe genuinely needs a restricted target, route it through
`run_kubectl_command`, which requires human approval.

### Escape hatch: disabling the target policy

`KUBECTL_DIAGNOSTIC_TARGET_POLICY_ENABLED=false` turns the whole layer-1 policy
off, for environments it misjudges — a cluster domain the suffix list can't
express, or an appliance that genuinely lives on a public address.

> **This disables every target check, including the metadata ranges that are
> otherwise not operator-configurable, and restores the pre-fix behaviour: an
> auto-approved probe can then be aimed at the cloud metadata service and its
> response returned to the agent.** The server logs a warning at startup and on
> every call while it is off.

Try these first, in order:

1. `KUBECTL_DIAGNOSTIC_INTERNAL_DNS_SUFFIXES` — if the problem is a custom cluster domain.
2. `KUBECTL_DIAGNOSTIC_ALLOW_EXTERNAL_TARGETS=true` — if the problem is legitimate external probing. Metadata/link-local stays denied.
3. `run_kubectl_command` — for a one-off that a human approves.

Only reach for the master switch if none of those fit. Disabling layer 1 makes
the egress NetworkPolicy your only remaining control, so apply it first if you
go this route.

The other guards are unaffected by this switch: the image allowlist,
shell-metacharacter rejection, and the flag-injection check still apply.

## Quick Start

Run every command below with `-n <namespace>`, the namespace HolmesGPT runs
in: the manifests carry no namespace, and the NetworkPolicy admits only pods of
that namespace.

```bash
# 1. The token HolmesGPT presents on every request (skip if the Holmes chart
#    already created holmes-mcp-auth for another integration)
kubectl create secret generic holmes-mcp-auth \
  --from-literal=token="$(openssl rand -hex 32)" -n <namespace>

# 2. Deploy the scoped RBAC (ServiceAccount + ClusterRole + binding, no cluster-admin).
#    The ClusterRoleBinding names the ServiceAccount's namespace, which -n does not set.
sed 's/namespace: default/namespace: <namespace>/' rbac.yaml | kubectl apply -f - -n <namespace>

# 3. Deploy the MCP server and lock ingress to HolmesGPT
kubectl apply -f deployment.yaml -f service.yaml -f networkpolicy.yaml -n <namespace>

# 4. Contain diagnostic pods' egress (metadata/link-local, external hosts).
#    NetworkPolicy is namespaced: apply this to EVERY namespace the agent may
#    run diagnostics in, not just the server's own namespace.
kubectl apply -f diagnostic-pod-networkpolicy.yaml -n <namespace>

# 5. Verify it's running
kubectl get pods -l app=kubernetes-remediation-mcp -n <namespace>
```

Then give HolmesGPT the token (see [HTTP transport
authentication](#http-transport-authentication)). To build the image yourself:
`docker build -t kubernetes-remediation-mcp:1.6.0 .`

## RBAC

`rbac.yaml` ships a **scoped, least-privilege `ClusterRole`** — not
`cluster-admin`. It is cluster-scoped because node operations require it, and
`secrets` is intentionally absent (defense in depth on top of the file-read
denylist). For stricter or namespaced setups, replace it with your own
`Role`/`ClusterRole`.

## HTTP transport authentication

With `--transport http` the server exposes its full tool surface — including
cluster mutations running under the pod's elevated ServiceAccount — to anyone
who can reach the port, and the human-approval gate for `run_kubectl_command`
lives in the HolmesGPT client, so it only binds callers that go through
HolmesGPT. Every request must therefore carry `Authorization: Bearer <token>`
matching `MCP_AUTH_TOKEN` (compared in constant time; anything else gets `401`),
and the server refuses to start without the variable. `MCP_AUTH_DISABLED=true`
is the explicit opt-out for local testing.

The Holmes Helm chart (`mcpAddons.auth`) creates one token Secret per release
and wires both sides of every MCP addon automatically. For manual deployments,
`deployment.yaml` reads the token from the `holmes-mcp-auth` Secret created in
the Quick Start; mount the same Secret on the HolmesGPT pod as `MCP_AUTH_TOKEN`
and send it from the toolset's `extra_headers`:

```yaml
mcp_servers:
  kubernetes_remediation:
    config:
      url: "http://kubernetes-remediation-mcp.<namespace>.svc.cluster.local:8000/mcp"
      mode: streamable-http
      extra_headers:
        Authorization: "Bearer {{ env.MCP_AUTH_TOKEN }}"
```

## NetworkPolicy

`networkpolicy.yaml` is ingress-only and locks inbound traffic to HolmesGPT
pods (`app: holmes`) in the server's own namespace. It restricts only ingress,
so it can never break the MCP server → apiserver path. It is inert where the
CNI doesn't enforce NetworkPolicy, which is why the bearer token above is
required rather than optional: the policy narrows who can reach the port, the
token decides who can use it. Verify the HolmesGPT pod label matches your
deployment before relying on enforcement.

`diagnostic-pod-networkpolicy.yaml` is egress-only and applies to the short-lived
pods created by `run_preapproved_diagnostic_image` (selected by the
`robusta.dev/diagnostic-pod: "true"` label the server stamps on them). It allows
cluster DNS and RFC1918 egress, which denies cloud metadata, link-local, loopback
and the public internet. See [Diagnostic-pod target
policy](#diagnostic-pod-target-policy) for why this is required alongside the
server-side checks and not instead of them.

Two deployment notes: NetworkPolicy is **namespaced**, so apply this manifest to
every namespace diagnostics may run in (the tool takes the namespace from the
caller); and it is inert on a CNI that does not enforce NetworkPolicy. Confirm
enforcement before relying on it:

```bash
kubectl run np-test --rm -i --restart=Never -n <namespace> \
  --image=curlimages/curl:8.11.1 \
  --overrides='{"metadata":{"labels":{"robusta.dev/diagnostic-pod":"true"}}}' \
  -- curl -s -m 5 http://169.254.169.254/    # must time out, not answer
```

## Holmes integration

```yaml
mcp_servers:
  kubernetes_remediation:
    description: "Kubernetes remediation & deep diagnostics — execute kubectl and run diagnostic pods"
    config:
      url: "http://kubernetes-remediation-mcp.default.svc.cluster.local:8000/mcp"
      mode: streamable-http
    approval_required_tools:
      - "run_kubectl_command"
```

Only the mutating fallback (`run_kubectl_command`) is listed under
`approval_required_tools` — the read-only tools, the GPU diagnostics
included, run immediately.

## Testing

```bash
# Unit tests for the policy/validator logic (no cluster needed)
pip install -r requirements.txt pytest
pytest test_kubernetes_remediation.py

# Run the server locally (HTTP transport)
python kubernetes_remediation.py --transport http --host 0.0.0.0 --port 8000
```

## File Structure

```
kubernetes-remediation/
├── kubernetes_remediation.py        # MCP server
├── test_kubernetes_remediation.py   # Unit tests (policy/validators)
├── requirements.txt                 # Python dependencies
├── Dockerfile                       # Container image
├── deployment.yaml                  # Deployment + ConfigMap env
├── service.yaml                     # Service
├── networkpolicy.yaml               # Ingress-only NetworkPolicy (MCP server)
├── diagnostic-pod-networkpolicy.yaml # Egress NetworkPolicy for diagnostic pods
├── rbac.yaml                        # Scoped ServiceAccount/ClusterRole/binding
└── README.md                        # This file
```
