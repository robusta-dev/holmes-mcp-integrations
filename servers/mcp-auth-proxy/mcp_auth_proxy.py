#!/usr/bin/env python3
"""Bearer-token gate in front of an MCP server that listens on loopback.

    mcp_auth_proxy.py [-- <upstream command> [args...]]

Every request must carry `Authorization: Bearer $MCP_AUTH_TOKEN`; the header is
compared in constant time and never forwarded, so the upstream sees the proxy as
an anonymous local client. When a command follows `--` it is started as a child,
the proxy waits for the upstream port to accept connections before serving, and
exits with the child's code when it stops.

MCP_AUTH_TOKEN          required unless MCP_AUTH_DISABLED=true
MCP_AUTH_DISABLED       "true" serves without a token when none is set (not for production)
MCP_AUTH_PROXY_HOST     listen address, default 0.0.0.0
MCP_AUTH_PROXY_PORT     listen port, default 8000
MCP_AUTH_UPSTREAM_URL   default http://127.0.0.1:8001
MCP_AUTH_OPEN_PATHS     GET paths served without a token, default /healthz,/readyz
"""
import hmac
import logging
import os
import socket
import subprocess
import sys
import threading
import time
from urllib.parse import urlsplit

import httpx
import uvicorn
from starlette.applications import Starlette
from starlette.background import BackgroundTask
from starlette.responses import JSONResponse, StreamingResponse
from starlette.routing import Route

SINGLE_HOP_HEADERS = {"connection", "keep-alive", "proxy-authenticate", "proxy-authorization", "te", "trailers",
                      "transfer-encoding", "upgrade", "host", "content-length"}
UPSTREAM_WAIT_SEC = 180


def env_flag(name):
    return os.environ.get(name, "").strip().lower() == "true"


def configured_token():
    token = os.environ.get("MCP_AUTH_TOKEN", "")
    if token:
        return token
    if env_flag("MCP_AUTH_DISABLED"):
        logging.warning("MCP_AUTH_DISABLED=true: serving without a token")
        return ""
    sys.exit("MCP_AUTH_TOKEN is not set. Set it, or set MCP_AUTH_DISABLED=true to serve without one.")


def open_paths():
    return {p.strip() for p in os.environ.get("MCP_AUTH_OPEN_PATHS", "/healthz,/readyz").split(",") if p.strip()}


def presented_token(request):
    scheme, _, credentials = request.headers.get("authorization", "").partition(" ")
    return credentials.strip() if scheme.lower() == "bearer" else ""


def build_app(token, upstream, open_get_paths=frozenset()):
    netloc = urlsplit(upstream).netloc
    # SSE streams stay open for the life of a session, so the pool must not cap them.
    client = httpx.AsyncClient(timeout=httpx.Timeout(None, connect=5.0, pool=5.0),
                               limits=httpx.Limits(max_connections=None, max_keepalive_connections=20))
    expected = token.encode()

    def authorized(request):
        if not token or (request.method == "GET" and request.url.path in open_get_paths):
            return True
        return hmac.compare_digest(presented_token(request).encode(), expected)

    async def proxy(request):
        if not authorized(request):
            return JSONResponse({"error": "Unauthorized: missing or invalid bearer token"}, 401,
                                {"WWW-Authenticate": "Bearer"})
        headers = {k: v for k, v in request.headers.items()
                   if k.lower() not in SINGLE_HOP_HEADERS and k.lower() != "authorization"}
        headers["host"] = netloc
        try:
            response = await client.send(client.build_request(
                request.method, upstream + request.url.path, params=request.query_params,
                content=await request.body(), headers=headers), stream=True)
        except httpx.RequestError as e:
            logging.error("upstream %s unreachable: %s", upstream, e)
            return JSONResponse({"error": "upstream MCP server unreachable"}, 502)
        return StreamingResponse(response.aiter_raw(), response.status_code,
                                 {k: v for k, v in response.headers.items() if k.lower() not in SINGLE_HOP_HEADERS},
                                 background=BackgroundTask(response.aclose))

    return Starlette(routes=[Route("/{path:path}", proxy, methods=["GET", "POST", "DELETE", "OPTIONS"])])


def wait_for_upstream(upstream, child):
    host, port = urlsplit(upstream).hostname, urlsplit(upstream).port
    deadline = time.monotonic() + UPSTREAM_WAIT_SEC
    while time.monotonic() < deadline:
        if child is not None and child.poll() is not None:
            sys.exit(f"upstream command exited with code {child.returncode} before listening on {upstream}")
        try:
            with socket.create_connection((host, port), timeout=1):
                return
        except OSError:
            time.sleep(0.5)
    sys.exit(f"upstream MCP server did not listen on {upstream} within {UPSTREAM_WAIT_SEC}s")


def main():
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s mcp-auth-proxy %(message)s")
    token = configured_token()
    upstream = os.environ.get("MCP_AUTH_UPSTREAM_URL", "http://127.0.0.1:8001").rstrip("/")
    command = sys.argv[sys.argv.index("--") + 1:] if "--" in sys.argv else []

    child = subprocess.Popen(command) if command else None
    stopping = threading.Event()

    def exit_with_child():
        code = child.wait()
        if not stopping.is_set():
            logging.error("upstream command exited with code %s", code)
            os._exit(code or 1)

    if child is not None:
        threading.Thread(target=exit_with_child, daemon=True).start()
    try:
        wait_for_upstream(upstream, child)
        uvicorn.run(build_app(token, upstream, open_paths()), host=os.environ.get("MCP_AUTH_PROXY_HOST", "0.0.0.0"),
                    port=int(os.environ.get("MCP_AUTH_PROXY_PORT", "8000")), log_level="warning")
    finally:
        stopping.set()
        if child is not None:
            child.terminate()


if __name__ == "__main__":
    main()
