#!/usr/bin/env python3
import hmac
import json
import logging
import os
import subprocess
import sys
import threading

import httpx
import uvicorn
from starlette.applications import Starlette
from starlette.background import BackgroundTask
from starlette.responses import JSONResponse, StreamingResponse
from starlette.routing import Route

from github_app_auth import AppTokens, TokenError, extract_owner, static_token

UPSTREAM_PORT = os.environ.get("GITHUB_MCP_UPSTREAM_PORT", "8081")
UPSTREAM = f"http://127.0.0.1:{UPSTREAM_PORT}"
SINGLE_HOP_HEADERS = {"connection", "keep-alive", "proxy-authenticate", "proxy-authorization", "te",
                      "trailers", "transfer-encoding", "upgrade", "host", "content-length"}


def relayable(headers):
    return {k: v for k, v in headers.items() if k.lower() not in SINGLE_HOP_HEADERS}


def inbound(headers):
    """Client headers forwarded upstream. The X-MCP-* headers select github-mcp-server's
    toolsets and read-only mode per request, so they stay with the deployment's settings."""
    return {k: v for k, v in relayable(headers).items()
            if k.lower() != "authorization" and not k.lower().startswith("x-mcp-")}


def configured_auth_token():
    token = os.environ.get("MCP_AUTH_TOKEN", "")
    if token:
        return token
    if os.environ.get("MCP_AUTH_DISABLED", "").strip().lower() == "true":
        logging.warning("MCP_AUTH_DISABLED=true: serving without a token")
        return ""
    sys.exit("MCP_AUTH_TOKEN is not set. Set it, or set MCP_AUTH_DISABLED=true to serve without one.")


def presented_auth_token(request):
    scheme, _, credentials = request.headers.get("authorization", "").partition(" ")
    return credentials.strip() if scheme.lower() == "bearer" else ""


def rpc_error(body, message):
    logging.error(message)
    return JSONResponse({"jsonrpc": "2.0", "id": body.get("id") if isinstance(body, dict) else None,
                         "error": {"code": -32603, "message": message}}, status_code=502)


def build_app(tokens, auth_token=""):
    client = httpx.AsyncClient(timeout=httpx.Timeout(300.0, connect=5.0))
    expected = auth_token.encode()

    async def health(request):
        ready = request.url.path == "/healthz" or tokens.ready()
        return JSONResponse({"status": "ok" if ready else "not ready"}, 200 if ready else 503)

    async def proxy(request):
        if auth_token and not hmac.compare_digest(presented_auth_token(request).encode(), expected):
            return JSONResponse({"error": "Unauthorized: missing or invalid bearer token"}, 401,
                                {"WWW-Authenticate": "Bearer"})
        raw = await request.body()
        try:
            body = json.loads(raw) if raw else None
        except ValueError:
            body = None
        try:
            token = tokens.token_for(extract_owner(body))
            upstream = await client.send(client.build_request(
                request.method, UPSTREAM + request.url.path, content=raw,
                headers=inbound(request.headers) | {"authorization": f"Bearer {token}"}),
                stream=True)
        except TokenError as e:
            return rpc_error(body, f"No GitHub App installation token: {e}")
        except httpx.RequestError as e:
            return rpc_error(body, f"github-mcp-server unreachable at {UPSTREAM}: {e}")
        return StreamingResponse(upstream.aiter_raw(), upstream.status_code,
                                 relayable(upstream.headers),
                                 background=BackgroundTask(upstream.aclose))

    return Starlette(routes=[Route("/healthz", health), Route("/readyz", health),
                             Route("/{path:path}", proxy, methods=["GET", "POST", "DELETE"])])


def build_tokens():
    app_id, private_key = os.environ.get("GITHUB_APP_ID"), os.environ.get("GITHUB_APP_PRIVATE_KEY")
    pinned = os.environ.get("GITHUB_APP_INSTALLATION_ID")
    if os.environ.get("GITHUB_APP_TOKEN_REFRESH_INTERVAL_SEC"):
        logging.warning("GITHUB_APP_TOKEN_REFRESH_INTERVAL_SEC is deprecated and ignored")
    if app_id and private_key:
        tokens = AppTokens(app_id, private_key, pinned)
        if pinned:
            tokens.token_for(None)
        else:
            tokens.discover()
        return tokens
    if pat := os.environ.get("GITHUB_PERSONAL_ACCESS_TOKEN"):
        return static_token(pat)
    sys.exit("Set GITHUB_APP_ID and GITHUB_APP_PRIVATE_KEY (GITHUB_APP_INSTALLATION_ID is optional,"
             " omit it to serve every organization the App is installed on), or "
             "GITHUB_PERSONAL_ACCESS_TOKEN.")


def upstream_command():
    """github-mcp-server reads GITHUB_TOOLSETS and GITHUB_TOOLS from the environment itself;
    read-only mode is on unless GITHUB_READ_ONLY=false."""
    command = ["github-mcp-server", "http", "--port", UPSTREAM_PORT, "--listen-host", "127.0.0.1"]
    if os.environ.get("GITHUB_READ_ONLY", "true").strip().lower() != "false":
        command.append("--read-only")
    return command


def main():
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    auth_token = configured_auth_token()
    tokens = build_tokens()
    upstream = subprocess.Popen(upstream_command())
    stopping = threading.Event()

    def exit_with_upstream():
        code = upstream.wait()
        if not stopping.is_set():
            logging.error("github-mcp-server exited with code %s", code)
            os._exit(1)

    threading.Thread(target=exit_with_upstream, daemon=True).start()
    try:
        uvicorn.run(build_app(tokens, auth_token), host="0.0.0.0",
                    port=int(os.environ.get("GITHUB_MCP_PROXY_PORT", "8000")), log_level="warning")
    finally:
        stopping.set()
        upstream.terminate()


if __name__ == "__main__":
    main()
