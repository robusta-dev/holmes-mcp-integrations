# Prefect MCP Server

An MCP server that provides Prefect integration for workflow orchestration and monitoring. Uses the [prefect-mcp](https://pypi.org/project/prefect-mcp/) server wrapped with Supergateway to expose it as an HTTP/SSE endpoint.

## Overview

This MCP server enables Holmes to interact with Prefect for workflow troubleshooting and monitoring. It can be used to:

- List and inspect flow runs, deployments, and work pools
- Retrieve logs from flow and task runs
- Check worker health and queue backlogs
- Investigate failed or crashed runs
- Trigger deployments

## Architecture

```
Holmes -> Remote MCP (SSE) -> Supergateway -> prefect-mcp-server (STDIO) -> Prefect API
                                    |
                    Running in Kubernetes as Deployment
                    (Credentials via Kubernetes Secrets)
```

The prefect-mcp server is pre-installed at Docker build time (no runtime network required). Supergateway wraps the stdio transport as an SSE HTTP endpoint.

## Quick Start

### 1. Create the secret with your Prefect credentials

**For Prefect Cloud:**

1. Go to [Prefect Cloud](https://app.prefect.cloud)
2. Navigate to your workspace settings to get the API URL
3. Create an API key at Settings -> API Keys

**For self-hosted Prefect:**

1. Use your Prefect server URL (e.g., `http://prefect-server:4200/api`)
2. API key is optional unless you've configured authentication

Run every `kubectl` command in this guide with `-n <namespace>`, the namespace
HolmesGPT runs in: the manifests carry no namespace, and `networkpolicy.yaml`
admits only HolmesGPT pods of the namespace it is applied to.

```bash
# Edit secret.yaml with your actual credentials first
kubectl apply -f secret.yaml -n <namespace>
```

### 2. Deploy the MCP server

```bash
# The bearer token HolmesGPT presents on every MCP request. One Secret serves
# every manually deployed MCP server in the namespace; skip if it exists.
kubectl create secret generic holmes-mcp-auth \
  --from-literal=token="$(openssl rand -hex 32)" -n <namespace>

# Deploy the MCP server and lock ingress to HolmesGPT
kubectl apply -f deployment.yaml -f service.yaml -f networkpolicy.yaml -n <namespace>

# Verify it's running
kubectl get pods -l app=prefect-mcp -n <namespace>
kubectl logs -l app=prefect-mcp -n <namespace>
```

### 3. Configure Holmes

Add the MCP server to your Holmes helm values:

```yaml
mcp_servers:
  prefect:
    description: "Prefect workflow orchestration and monitoring"
    config:
      url: "http://prefect-mcp.<namespace>.svc.cluster.local:8000/sse"
      mode: sse
      extra_headers:
        Authorization: "Bearer {{ env.MCP_AUTH_TOKEN }}"
    llm_instructions: |
      Use Prefect tools to investigate workflow failures, check flow run status, and troubleshoot orchestration issues.
      When investigating a failed flow run:
        1. First get the flow run details to understand what failed
        2. Retrieve the logs for the failed flow/task run
        3. Check if the deployment is healthy and workers are running
        4. Look at recent runs of the same flow to identify patterns
```

HolmesGPT must send the same token on every request. Mount the Secret on the
Holmes pod and reference it from the toolset's `extra_headers`:

```yaml
# Holmes helm values
additionalEnvVars:
  - name: MCP_AUTH_TOKEN
    valueFrom:
      secretKeyRef:
        name: holmes-mcp-auth
        key: token
```

If the Holmes chart already deploys an MCP addon (`mcpAddons.*`), it mounts
`MCP_AUTH_TOKEN` on the Holmes pod itself from its own Secret,
`<release>-mcp-auth-token`: skip `additionalEnvVars` and point this
deployment's `secretKeyRef` at that Secret instead.

## Configuration

### Environment Variables

`MCP_AUTH_TOKEN` (required) is the bearer token every MCP request must carry; the container exits without it (`MCP_AUTH_DISABLED=true` serves without one, for local testing only).

| Variable | Description | Required |
|----------|-------------|----------|
| `PREFECT_API_URL` | Prefect API endpoint URL | Yes |
| `PREFECT_API_KEY` | Prefect Cloud API key | Cloud: Yes, Self-hosted: Optional |
| `PREFECT_API_AUTH_STRING` | Basic auth string (username:password) | Optional (self-hosted only) |

### Prefect Cloud vs Self-Hosted

| Setup | `PREFECT_API_URL` | Authentication |
|-------|-------------------|----------------|
| Cloud | `https://api.prefect.cloud/api/accounts/<id>/workspaces/<id>` | `PREFECT_API_KEY` (required) |
| Self-hosted | `http://prefect-server:4200/api` | `PREFECT_API_KEY` or `PREFECT_API_AUTH_STRING` (optional) |

## Security Considerations

1. **Credentials** - Store API keys in Kubernetes Secrets, never in plain text
2. **API Key Scope** - Use minimal permissions required for your use case
3. **Network Policies** - `networkpolicy.yaml` admits only HolmesGPT pods of the namespace to port 8000. It is inert on a CNI that does not enforce NetworkPolicy, so the bearer token above is required rather than optional
4. **Key Rotation** - Rotate API keys periodically and update the Kubernetes Secret
5. **Air-gapped** - The Docker image has all dependencies pre-installed; no outbound network access is needed at runtime

## Troubleshooting

### MCP Server Not Starting

```bash
# Check pod status
kubectl describe pod -l app=prefect-mcp

# Check logs for startup errors
kubectl logs -l app=prefect-mcp

# Verify secret exists
kubectl get secret prefect-mcp-credentials
```

### Authentication Errors

1. Verify the API key is valid in Prefect Cloud UI
2. Check that `PREFECT_API_URL` points to the correct workspace
3. For self-hosted, ensure the Prefect server is reachable from the cluster

### Connection Issues

```bash
# Test from within the cluster. The pod carries the label the NetworkPolicy
# admits and the token the server requires; the first SSE line is "event: endpoint".
kubectl run curl --image=curlimages/curl --rm -it --restart=Never --labels=app=holmes -n <namespace> -- \
  curl -sN -m 5 -H "Authorization: Bearer $(kubectl get secret holmes-mcp-auth -n <namespace> -o jsonpath='{.data.token}' | base64 -d)" \
  http://prefect-mcp:8000/sse
# holmes-mcp-auth is the Secret from the setup above; if the deployment reads the
# Holmes chart's <release>-mcp-auth-token instead, read the token from that one.

# Check service endpoints
kubectl get endpoints prefect-mcp

# Check if pod is ready
kubectl get pods -l app=prefect-mcp -o wide
```

## File Structure

```
prefect/
├── Dockerfile                    # Container image with Supergateway + prefect-mcp
├── auto-build-config.yaml        # Build configuration
├── build-push.sh                 # Build and push script
├── deployment.yaml               # Kubernetes Deployment
├── service.yaml                  # Kubernetes Service
├── secret.yaml                   # Credentials template
├── holmes-config/
│   └── prefect-toolset.yaml      # Holmes MCP configuration
└── README.md                     # This file
```

## References

- [prefect-mcp on PyPI](https://pypi.org/project/prefect-mcp/)
- [Prefect Documentation](https://docs.prefect.io/)
- [Prefect Cloud](https://app.prefect.cloud)
- [Supergateway](https://github.com/supercorp-ai/supergateway)
