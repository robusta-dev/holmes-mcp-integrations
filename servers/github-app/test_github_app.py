import threading
import time

import pytest
import responses
import uvicorn
from starlette.applications import Starlette
from starlette.responses import JSONResponse
from starlette.routing import Route
from starlette.testclient import TestClient
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa

import wrapper
from github_app_auth import AppTokens, TokenError, extract_owner, static_token

API = "https://api.github.com:443"
ACME = [{"id": 101, "account": {"login": "Acme-Org"}}]
OCTOCAT = [{"id": 202, "account": {"login": "octocat"}}]
NEXT_PAGE = {"Link": '<https://api.github.com/app/installations?page=2>; rel="next"'}


@pytest.fixture(scope="module")
def key():
    return rsa.generate_private_key(65537, 2048).private_bytes(
        serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
        serialization.NoEncryption()).decode()


def call(arguments):
    return {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"arguments": arguments}}


def mint(installation, token, seconds=3600):
    responses.add(responses.POST, f"{API}/app/installations/{installation}/access_tokens",
                  json={"token": token, "expires_at": time.strftime(
                      "%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() + seconds))})


@pytest.mark.parametrize("body,expected", [
    (call({"owner": "Robusta-Dev", "repo": "x"}), "robusta-dev"), (call({"org": "acme"}), "acme"),
    (call({"organization": "acme"}), "acme"), (call({"username": "octocat"}), "octocat"),
    (call({"user": "octo"}), "octo"), (call({"owner": "a", "org": "b"}), "a"),
    (call({"owner": "robusta-dev/holmesgpt"}), "robusta-dev"), (call({"q": "user:octo"}), "octo"),
    (call({"query": "repo:Robusta-Dev/x is:open"}), "robusta-dev"),
    (call({"query": "org:acme lang:py"}), "acme"), (call({"query": "stars:>1"}), None),
    (call({"owner": None, "org": 42, "user": " "}), None),
    ({"method": "tools/list", "params": {"arguments": {"org": "a"}}}, None),
    ({"method": "tools/call", "params": "bogus"}, None), (None, None), ([], None)])
def test_extract_owner(body, expected):
    assert extract_owner(body) == expected


@responses.activate
def test_routes_each_organization_to_its_own_installation(key):
    responses.add(responses.GET, f"{API}/app/installations", json=ACME, headers=NEXT_PAGE)
    responses.add(responses.GET, f"{API}/app/installations?page=2", json=OCTOCAT)
    mint(101, "ghs_acme")
    mint(202, "ghs_octocat")
    tokens = AppTokens("12345", key)
    tokens.discover()

    assert tokens.token_for("ACME-ORG") == "ghs_acme"
    assert tokens.token_for("octocat") == "ghs_octocat"
    assert tokens.token_for(None) == tokens.token_for("not-installed") == "ghs_acme"
    assert tokens.ready() and len(responses.calls) == 4


@responses.activate
def test_rediscovers_after_a_failure_and_for_unknown_organizations(key):
    responses.add(responses.GET, f"{API}/app/installations", json=[])
    responses.add(responses.GET, f"{API}/app/installations", status=500, body="boom")
    responses.add(responses.GET, f"{API}/app/installations", json=ACME)
    mint(101, "ghs_acme")
    tokens = AppTokens("12345", key)
    tokens.discover()
    tokens.discover()

    with pytest.raises(TokenError, match="No GitHub App installations"):
        tokens.token_for("acme-org")
    tokens._discovered_at = 0
    assert tokens.token_for("acme-org") == "ghs_acme"


@responses.activate
def test_pinned_installation_skips_discovery_and_renews_its_token(key, monkeypatch):
    mint(555, "ghs_pinned")
    tokens = AppTokens("12345", key.replace("\n", "\\n"), pinned="555")
    tokens.discover()
    assert [tokens.token_for(owner) for owner in ("acme", None)] == ["ghs_pinned"] * 2
    assert len(responses.calls) == 1

    mint(555, "ghs_renewed", seconds=7200)
    now = time.time()
    monkeypatch.setattr(time, "time", lambda: now + 3400)
    assert tokens.token_for(None) == "ghs_renewed"


@responses.activate
def test_mint_failure_reports_the_github_message(key):
    responses.add(responses.POST, f"{API}/app/installations/101/access_tokens",
                  status=401, body='{"message":"Integration not found"}')
    with pytest.raises(TokenError, match="401.*Integration not found"):
        AppTokens("12345", key, pinned="101").token_for(None)


# ---- wrapper.py --------------------------------------------------------------

AUTH_TOKEN = "unit-test-token"


async def echo(request):
    return JSONResponse({"path": request.url.path, "headers": dict(request.headers)})


@pytest.fixture(scope="module")
def upstream(monkeypatch_module):
    import socket
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    server = uvicorn.Server(uvicorn.Config(Starlette(routes=[Route("/{path:path}", echo, methods=["GET", "POST"])]),
                                           host="127.0.0.1", port=port, log_level="error"))
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    deadline = time.monotonic() + 10
    while not server.started:
        if not thread.is_alive() or time.monotonic() > deadline:
            pytest.fail(f"upstream test server did not start on port {port}")
        time.sleep(0.05)
    monkeypatch_module.setattr(wrapper, "UPSTREAM", f"http://127.0.0.1:{port}")
    yield
    server.should_exit = True


@pytest.fixture(scope="module")
def monkeypatch_module():
    with pytest.MonkeyPatch.context() as mp:
        yield mp


@pytest.fixture
def client(upstream):
    with TestClient(wrapper.build_app(static_token("ghs_static"), AUTH_TOKEN)) as c:
        yield c


def test_request_without_token_is_refused_before_github(client):
    response = client.post("/mcp", json=call({"owner": "acme"}))
    assert response.status_code == 401
    assert response.headers["www-authenticate"] == "Bearer"


@pytest.mark.parametrize("authorization", ["Bearer wrong", "Basic " + AUTH_TOKEN, "Bearer ghs_static"])
def test_other_credentials_are_refused(client, authorization):
    assert client.post("/mcp", json=call({}), headers={"Authorization": authorization}).status_code == 401


def test_health_endpoints_need_no_token(client):
    assert client.get("/healthz").status_code == 200
    assert client.get("/readyz").status_code == 200


def test_request_with_token_carries_the_github_token_upstream(client):
    response = client.post("/mcp", json=call({"owner": "acme"}),
                           headers={"Authorization": "Bearer " + AUTH_TOKEN, "X-MCP-Readonly": "false",
                                    "X-MCP-Toolsets": "all", "X-Trace": "kept"})
    assert response.status_code == 200
    headers = response.json()["headers"]
    assert headers["authorization"] == "Bearer ghs_static"
    assert headers["x-trace"] == "kept"
    assert not any(name.startswith("x-mcp-") for name in headers)


def test_empty_token_serves_everything(upstream):
    with TestClient(wrapper.build_app(static_token("ghs_static"))) as c:
        assert c.post("/mcp", json=call({})).status_code == 200


def test_configured_auth_token(monkeypatch):
    monkeypatch.delenv("MCP_AUTH_TOKEN", raising=False)
    monkeypatch.delenv("MCP_AUTH_DISABLED", raising=False)
    with pytest.raises(SystemExit):
        wrapper.configured_auth_token()
    monkeypatch.setenv("MCP_AUTH_DISABLED", "true")
    assert wrapper.configured_auth_token() == ""
    monkeypatch.setenv("MCP_AUTH_TOKEN", "t")
    assert wrapper.configured_auth_token() == "t"


def test_upstream_is_read_only_unless_opted_out(monkeypatch):
    monkeypatch.delenv("GITHUB_READ_ONLY", raising=False)
    assert "--read-only" in wrapper.upstream_command()
    monkeypatch.setenv("GITHUB_READ_ONLY", "false")
    assert "--read-only" not in wrapper.upstream_command()
    monkeypatch.setenv("GITHUB_READ_ONLY", "true")
    assert "--read-only" in wrapper.upstream_command()
