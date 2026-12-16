"""Unit tests for mcp_auth_proxy: pytest servers/mcp-auth-proxy"""
import json
import os
import socket
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path

import pytest
import uvicorn
from starlette.applications import Starlette
from starlette.responses import JSONResponse, StreamingResponse
from starlette.routing import Route
from starlette.testclient import TestClient

import mcp_auth_proxy

TOKEN = "unit-test-token"


def free_port():
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


async def echo(request):
    return JSONResponse({"method": request.method, "path": request.url.path, "query": dict(request.query_params),
                         "headers": dict(request.headers), "body": (await request.body()).decode()})


async def events(request):
    async def stream():
        for i in range(3):
            yield f"data: event-{i}\n\n".encode()
    return StreamingResponse(stream(), media_type="text/event-stream")


@pytest.fixture(scope="module")
def upstream():
    port = free_port()
    app = Starlette(routes=[Route("/sse", events), Route("/{path:path}", echo, methods=["GET", "POST", "DELETE"])])
    server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="error"))
    threading.Thread(target=server.run, daemon=True).start()
    while not server.started:
        time.sleep(0.05)
    yield f"http://127.0.0.1:{port}"
    server.should_exit = True


@pytest.fixture
def client(upstream):
    with TestClient(mcp_auth_proxy.build_app(TOKEN, upstream, {"/healthz"})) as c:
        yield c


def test_request_without_token_is_refused(client):
    response = client.post("/mcp", json={"jsonrpc": "2.0"})
    assert response.status_code == 401
    assert response.headers["www-authenticate"] == "Bearer"
    assert "bearer token" in response.json()["error"]


@pytest.mark.parametrize("authorization", ["Bearer wrong", "Basic " + TOKEN, TOKEN, "Bearer "])
def test_other_credentials_are_refused(client, authorization):
    assert client.get("/mcp", headers={"Authorization": authorization}).status_code == 401


def test_request_with_token_reaches_upstream_without_it(client, upstream):
    response = client.post("/mcp?session=abc", content=b'{"id": 1}',
                           headers={"Authorization": "Bearer " + TOKEN, "X-Custom": "kept", "Content-Type": "application/json"})
    assert response.status_code == 200
    seen = response.json()
    assert seen["method"] == "POST" and seen["path"] == "/mcp" and seen["query"] == {"session": "abc"}
    assert seen["body"] == '{"id": 1}'
    assert "authorization" not in seen["headers"]
    assert seen["headers"]["x-custom"] == "kept"
    assert seen["headers"]["host"] == upstream.removeprefix("http://")


def test_open_path_is_served_without_token_for_get_only(client):
    assert client.get("/healthz").status_code == 200
    assert client.post("/healthz").status_code == 401


def test_streamed_response_passes_through(client):
    with client.stream("GET", "/sse", headers={"Authorization": "Bearer " + TOKEN}) as response:
        assert response.headers["content-type"].startswith("text/event-stream")
        assert b"".join(response.iter_raw()) == b"data: event-0\n\ndata: event-1\n\ndata: event-2\n\n"


def test_unreachable_upstream_answers_502(client):
    with TestClient(mcp_auth_proxy.build_app(TOKEN, f"http://127.0.0.1:{free_port()}")) as c:
        assert c.get("/mcp", headers={"Authorization": "Bearer " + TOKEN}).status_code == 502


def test_empty_token_serves_everything(upstream):
    with TestClient(mcp_auth_proxy.build_app("", upstream)) as c:
        assert c.get("/mcp").status_code == 200


def test_configured_token_exits_when_unset(monkeypatch):
    monkeypatch.delenv("MCP_AUTH_TOKEN", raising=False)
    monkeypatch.delenv("MCP_AUTH_DISABLED", raising=False)
    with pytest.raises(SystemExit):
        mcp_auth_proxy.configured_token()
    monkeypatch.setenv("MCP_AUTH_DISABLED", "true")
    assert mcp_auth_proxy.configured_token() == ""
    monkeypatch.setenv("MCP_AUTH_TOKEN", "t")
    assert mcp_auth_proxy.configured_token() == "t"


def test_open_paths_env(monkeypatch):
    monkeypatch.setenv("MCP_AUTH_OPEN_PATHS", "/health, /ready")
    assert mcp_auth_proxy.open_paths() == {"/health", "/ready"}


def status(url, headers=None):
    """HTTP status, 0 while nothing listens."""
    try:
        with urllib.request.urlopen(urllib.request.Request(url, headers=headers or {}), timeout=5) as r:
            return r.status
    except urllib.error.HTTPError as e:
        return e.code
    except urllib.error.URLError:
        return 0


def test_main_runs_the_upstream_command_and_follows_its_exit(tmp_path):
    proxy_port, upstream_port = free_port(), free_port()
    env = os.environ | {"MCP_AUTH_TOKEN": TOKEN, "MCP_AUTH_PROXY_PORT": str(proxy_port), "MCP_AUTH_PROXY_HOST": "127.0.0.1",
                        "MCP_AUTH_UPSTREAM_URL": f"http://127.0.0.1:{upstream_port}"}
    proc = subprocess.Popen([sys.executable, str(Path(__file__).with_name("mcp_auth_proxy.py")), "--", sys.executable,
                             "-m", "http.server", str(upstream_port), "--bind", "127.0.0.1", "--directory", str(tmp_path)],
                            env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    try:
        deadline = time.time() + 30
        while status(f"http://127.0.0.1:{proxy_port}/") == 0:
            assert time.time() < deadline, "proxy did not start"
            time.sleep(0.2)
        assert status(f"http://127.0.0.1:{proxy_port}/") == 401
        assert status(f"http://127.0.0.1:{proxy_port}/", {"Authorization": "Bearer " + TOKEN}) == 200
        subprocess.run(["pkill", "-f", f"http.server {upstream_port}"], check=True)
        assert proc.wait(timeout=15) != 0
    finally:
        proc.kill()


def test_main_exits_when_the_upstream_command_fails_to_start():
    env = os.environ | {"MCP_AUTH_TOKEN": TOKEN, "MCP_AUTH_PROXY_PORT": str(free_port()),
                        "MCP_AUTH_UPSTREAM_URL": f"http://127.0.0.1:{free_port()}"}
    result = subprocess.run([sys.executable, str(Path(__file__).with_name("mcp_auth_proxy.py")), "--", "false"],
                            env=env, capture_output=True, text=True, timeout=30)
    assert result.returncode != 0
    assert "exited with code 1" in result.stderr
