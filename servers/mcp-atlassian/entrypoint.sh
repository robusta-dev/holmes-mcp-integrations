#!/bin/sh
# Runs mcp-atlassian on loopback behind mcp_auth_proxy.py. The proxy listens on
# PORT (the port the pod exposes, default 8000) and forwards to the server on
# 127.0.0.1:8001 without the Authorization header, so the server falls back to
# its configured Atlassian credentials. Caller --host/--port arguments are
# dropped: the server's address is fixed by this layout.
export MCP_AUTH_PROXY_PORT="${PORT:-8000}"
export HOST=127.0.0.1 PORT=8001

skip=0
for arg in "$@"; do
  shift
  if [ "$skip" = 1 ]; then skip=0; continue; fi
  case "$arg" in
    --host|--port) skip=1; continue ;;
    --host=*|--port=*) continue ;;
  esac
  set -- "$@" "$arg"
done

exec /app/.venv/bin/python /app/mcp_auth_proxy.py -- /app/.venv/bin/mcp-atlassian "$@"
