"""HTTP transport: bearer gate and a full MCP round trip over ASGI. No network access."""

from __future__ import annotations

import json
from typing import Any

import pytest
from fake_github import FakeGitHub, ok, repo
from starlette.testclient import TestClient

import gh_mcp.server
from gh_mcp.http import BEARER_TOKEN_ENV, create_http_app

ENV = {"GITHUB_PAT": "test-token"}


def _install_fake_github(monkeypatch: pytest.MonkeyPatch, fake: FakeGitHub) -> None:
    monkeypatch.setattr(gh_mcp.server, "GitHubClient", fake.client)


def _mcp_headers(extra: dict[str, str] | None = None) -> dict[str, str]:
    headers = {
        "Accept": "application/json, text/event-stream",
        "Content-Type": "application/json",
    }
    headers.update(extra or {})
    return headers


def _post_initialize(client: TestClient, headers: dict[str, str]) -> Any:
    return client.post(
        "/mcp",
        json={
            "jsonrpc": "2.0",
            "id": 1,
            "method": "initialize",
            "params": {
                "protocolVersion": "2025-03-26",
                "capabilities": {},
                "clientInfo": {"name": "test", "version": "0"},
            },
        },
        headers=headers,
    )


def _json_rpc(response: Any) -> dict[str, Any]:
    if response.headers.get("content-type", "").startswith("text/event-stream"):
        events = [json.loads(line.removeprefix("data: ")) for line in response.text.splitlines() if line.startswith("data: ")]
        return events[0]
    return json.loads(response.text)


# ---------- bearer gate ----------


def test_bearer_token_required_and_github_never_called(monkeypatch: pytest.MonkeyPatch):
    fake = FakeGitHub(lambda _request: ok([repo("owner/repo")]))
    _install_fake_github(monkeypatch, fake)
    app = create_http_app(env=ENV | {BEARER_TOKEN_ENV: "s3cret"})
    with TestClient(app) as client:
        response = _post_initialize(client, _mcp_headers())
        assert response.status_code == 401
        assert response.headers["WWW-Authenticate"] == "Bearer"
        assert fake.requests == []


def test_bearer_token_wrong_scheme_or_value_rejected(monkeypatch: pytest.MonkeyPatch):
    _install_fake_github(monkeypatch, FakeGitHub(lambda _request: ok([repo("owner/repo")])))
    app = create_http_app(env=ENV | {BEARER_TOKEN_ENV: "s3cret"})
    with TestClient(app) as client:
        for header in ("Basic s3cret", "Bearer nope", "bearer ", "s3cret"):
            response = _post_initialize(client, _mcp_headers({"Authorization": header}))
            assert response.status_code == 401, header


def test_bearer_token_absent_env_allows_all(monkeypatch: pytest.MonkeyPatch):
    _install_fake_github(monkeypatch, FakeGitHub(lambda _request: ok([repo("owner/repo")])))
    app = create_http_app(env=ENV)
    with TestClient(app) as client:
        response = _post_initialize(client, _mcp_headers())
        assert response.status_code == 200
        assert "result" in _json_rpc(response)


# ---------- full MCP round trip ----------


def test_initialize_list_tools_call_tool(monkeypatch: pytest.MonkeyPatch):
    fake = FakeGitHub(lambda _request: ok([repo("raystyle/gh-mcp")]))
    _install_fake_github(monkeypatch, fake)
    app = create_http_app(env=ENV | {BEARER_TOKEN_ENV: "s3cret"})
    auth = {"Authorization": "Bearer s3cret"}

    with TestClient(app) as client:
        response = _post_initialize(client, _mcp_headers(auth))
        assert response.status_code == 200
        result = _json_rpc(response)["result"]
        assert result["protocolVersion"] == "2025-03-26"
        assert result["serverInfo"]["name"] == "gh-mcp"
        assert "mcp-session-id" not in response.headers  # stateless: no session tracking

        listed = _json_rpc(
            client.post(
                "/mcp",
                json={"jsonrpc": "2.0", "id": 2, "method": "tools/list"},
                headers=_mcp_headers(auth),
            )
        )
        tool_names = {tool["name"] for tool in listed["result"]["tools"]}
        assert tool_names == {
            "get_commit",
            "get_file_contents",
            "get_issue",
            "get_pull_request",
            "graph_build",
            "graph_list",
            "graph_query",
            "search_code",
            "search_commits",
            "search_issues",
            "search_pull_requests",
            "search_repositories",
        }

        called = _json_rpc(
            client.post(
                "/mcp",
                json={
                    "jsonrpc": "2.0",
                    "id": 3,
                    "method": "tools/call",
                    "params": {
                        "name": "search_repositories",
                        "arguments": {"query": "mcp server", "limit": 5},
                    },
                },
                headers=_mcp_headers(auth),
            )
        )
        content = called["result"]["content"]
        assert any("raystyle/gh-mcp" in part.get("text", "") for part in content)


def test_stateless_no_session_required(monkeypatch: pytest.MonkeyPatch):
    fake = FakeGitHub(lambda _request: ok([repo("owner/repo")]))
    _install_fake_github(monkeypatch, fake)
    app = create_http_app(env=ENV | {BEARER_TOKEN_ENV: "s3cret"})
    auth = {"Authorization": "Bearer s3cret"}
    with TestClient(app) as client:
        response = _post_initialize(client, _mcp_headers(auth))
        assert response.status_code == 200

        listed = _json_rpc(
            client.post(
                "/mcp",
                json={"jsonrpc": "2.0", "id": 2, "method": "tools/list"},
                headers=_mcp_headers(auth),
            )
        )
        names = {tool["name"] for tool in listed["result"]["tools"]}
        assert "search_repositories" in names
