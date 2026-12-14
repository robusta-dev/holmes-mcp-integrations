# mcp-auth-proxy

Bearer-token gate for MCP servers that speak HTTP themselves. The proxy listens
on the pod's port, requires `Authorization: Bearer $MCP_AUTH_TOKEN` on every
request (compared in constant time, `401` otherwise) and forwards to the MCP
server on loopback without the header. It exits at startup without a token
unless `MCP_AUTH_DISABLED=true`.

Two ways to use it:

- **Inside an image**: `COPY --from=us-central1-docker.pkg.dev/genuine-flight-317411/mcp/mcp-auth-proxy:1.0.1 /app/mcp_auth_proxy.py /app/`,
  then `python3 /app/mcp_auth_proxy.py -- <server command>` as the CMD. The
  proxy starts the server, waits for the upstream port, and exits with the
  server's code when it stops. The image needs `starlette`, `uvicorn` and
  `httpx` (any MCP server built on FastMCP already has them). See
  `servers/aws`, `servers/azure` and `servers/mcp-atlassian`.
- **As a sidecar**: run this image next to a third-party MCP server that is
  bound to `127.0.0.1:8001`. See `servers/grafana/deployment.yaml`.

| Variable | Default | |
|---|---|---|
| `MCP_AUTH_TOKEN` | *(required)* | token every request must carry |
| `MCP_AUTH_DISABLED` | `false` | `true` serves without a token when none is set (local testing only) |
| `MCP_AUTH_PROXY_HOST` / `MCP_AUTH_PROXY_PORT` | `0.0.0.0` / `8000` | listen address |
| `MCP_AUTH_UPSTREAM_URL` | `http://127.0.0.1:8001` | the MCP server |
| `MCP_AUTH_OPEN_PATHS` | `/healthz,/readyz` | GET paths served without a token (probes) |

Tests: `pip install pytest starlette uvicorn httpx && pytest servers/mcp-auth-proxy`
