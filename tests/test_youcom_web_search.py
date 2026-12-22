# SPDX-License-Identifier: Apache-2.0
"""Focused tests for the optional You.com search provider in the web-search skill."""

from __future__ import annotations

import asyncio
import importlib.util
import json
from pathlib import Path

import httpx
import pytest

ROOT = Path(__file__).resolve().parents[1]
SEARCH_SCRIPT = ROOT / "builtin" / "skills" / "web-search" / "scripts" / "search.py"


def _load_search():
    spec = importlib.util.spec_from_file_location("web_search_skill_search", SEARCH_SCRIPT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


search = _load_search()

YOUCOM_PAYLOAD = {
    "metadata": {"query": "python pathlib"},
    "results": {
        "web": [
            {
                "title": "pathlib docs",
                "url": "https://docs.python.org/3/library/pathlib.html",
                "description": "Object-oriented filesystem paths.",
                "snippets": ["Path classes for filesystem paths."],
            },
            {
                "title": "pathlib tutorial",
                "url": "https://example.com/pathlib",
                "description": "A tutorial.",
                "snippets": [],
            },
        ]
    },
}


class FakeResponse:
    def __init__(self, status_code=200, body=None, text=None, content_type="application/json"):
        self.status_code = status_code
        self._body = body
        self.text = text if text is not None else json.dumps(body)
        self.headers = {"content-type": content_type}
        self.request = httpx.Request("POST", "https://example.invalid")

    def json(self):
        if self._body is None:
            return json.loads(self.text)
        return self._body

    def raise_for_status(self):
        if self.status_code >= 400:
            raise httpx.HTTPStatusError(
                f"HTTP {self.status_code}",
                request=self.request,
                response=httpx.Response(self.status_code, request=self.request),
            )


@pytest.fixture(autouse=True)
def clean_env(monkeypatch):
    for name in ("WEB_SEARCH_PROVIDER", "YDC_API_KEY", "TAVILY_API_KEY"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(search, "_config_env", dict)


def _mcp_result(payload, is_error=False):
    result = {"content": [{"type": "text", "text": payload if isinstance(payload, str) else json.dumps(payload)}]}
    if is_error:
        result["isError"] = True
    return {"jsonrpc": "2.0", "id": 1, "result": result}


# --- provider selection ---------------------------------------------------


def test_default_provider_is_tavily():
    assert search.resolve_provider({}) == "tavily"


def test_provider_from_config_env():
    assert search.resolve_provider({"WEB_SEARCH_PROVIDER": "youcom"}) == "youcom"
    assert search.resolve_provider({"WEB_SEARCH_PROVIDER": " YouCom "}) == "youcom"


def test_provider_from_process_env(monkeypatch):
    monkeypatch.setenv("WEB_SEARCH_PROVIDER", "youcom")
    assert search.resolve_provider({}) == "youcom"


def test_config_env_takes_precedence_over_process_env(monkeypatch):
    monkeypatch.setenv("WEB_SEARCH_PROVIDER", "youcom")
    assert search.resolve_provider({"WEB_SEARCH_PROVIDER": "tavily"}) == "tavily"


def test_web_search_defaults_to_tavily(monkeypatch):
    calls = []
    monkeypatch.setattr(search, "tavily_search", lambda q, **kw: calls.append((q, kw)) or "tavily-ok")
    monkeypatch.setattr(search, "youcom_search", lambda *a, **kw: pytest.fail("youcom should not be called"))
    assert search.web_search("hello", max_results=4) == "tavily-ok"
    assert calls == [("hello", {"search_depth": "basic", "max_results": 4, "include_raw_content": False})]


def test_web_search_uses_youcom_when_opted_in(monkeypatch):
    monkeypatch.setenv("WEB_SEARCH_PROVIDER", "youcom")
    monkeypatch.setattr(search, "tavily_search", lambda *a, **kw: pytest.fail("tavily should not be called"))
    monkeypatch.setattr(search, "youcom_search", lambda q, **kw: f"youcom:{q}:{kw['max_results']}")
    assert search.web_search("hello", max_results=2) == "youcom:hello:2"


def test_web_search_reports_unknown_provider(monkeypatch):
    monkeypatch.setenv("WEB_SEARCH_PROVIDER", "other")
    out = search.web_search("hello")
    assert out.startswith("ERR: Unknown WEB_SEARCH_PROVIDER 'other'")


# --- keyless MCP ----------------------------------------------------------


def test_keyless_mcp_search(monkeypatch):
    seen = {}

    def fake_post(url, json=None, headers=None, timeout=None):
        seen.update(url=url, payload=json, headers=headers)
        return FakeResponse(body=_mcp_result(YOUCOM_PAYLOAD))

    monkeypatch.setattr(httpx, "post", fake_post)
    monkeypatch.setattr(httpx, "get", lambda *a, **kw: pytest.fail("REST should not be called without a key"))

    out = search.youcom_search("python pathlib", max_results=2)

    assert seen["url"] == "https://api.you.com/mcp/free"
    assert seen["payload"]["method"] == "tools/call"
    assert seen["payload"]["params"]["name"] == "you-search"
    assert seen["payload"]["params"]["arguments"] == {"query": "python pathlib", "count": 2}
    assert "text/event-stream" in seen["headers"]["Accept"]
    assert "Authorization" not in seen["headers"]
    assert "X-API-Key" not in seen["headers"]
    assert "### Search Results for: python pathlib" in out
    assert "**[1] pathlib docs**" in out
    assert "URL: https://docs.python.org/3/library/pathlib.html" in out
    assert "Path classes for filesystem paths." in out
    assert "**[2] pathlib tutorial**" in out
    assert "A tutorial." in out


def test_keyless_mcp_sse_response(monkeypatch):
    body = "event: message\ndata: " + json.dumps(_mcp_result(YOUCOM_PAYLOAD)) + "\n\n"
    monkeypatch.setattr(
        httpx,
        "post",
        lambda *a, **kw: FakeResponse(text=body, body=None, content_type="text/event-stream"),
    )
    out = search.youcom_search("python pathlib", max_results=1)
    assert "**[1] pathlib docs**" in out
    assert "pathlib tutorial" not in out


def test_keyless_mcp_tool_error(monkeypatch):
    monkeypatch.setattr(
        httpx, "post", lambda *a, **kw: FakeResponse(body=_mcp_result("Error: Query is required", is_error=True))
    )
    out = search.youcom_search("python pathlib")
    assert out.startswith("ERR: You.com search failed: MCP tool error: Error: Query is required")


def test_keyless_mcp_jsonrpc_error(monkeypatch):
    body = {"jsonrpc": "2.0", "id": 1, "error": {"code": -32601, "message": "Method not found"}}
    monkeypatch.setattr(httpx, "post", lambda *a, **kw: FakeResponse(body=body))
    out = search.youcom_search("python pathlib")
    assert out == "ERR: You.com search failed: MCP error: Method not found"


# --- keyed REST -----------------------------------------------------------


def test_keyed_rest_search(monkeypatch):
    seen = {}

    def fake_get(url, params=None, headers=None, timeout=None):
        seen.update(url=url, params=params, headers=headers)
        return FakeResponse(body=YOUCOM_PAYLOAD)

    monkeypatch.setattr(httpx, "get", fake_get)
    monkeypatch.setattr(httpx, "post", lambda *a, **kw: pytest.fail("MCP should not be called with a key"))

    out = search.youcom_search("python pathlib", max_results=3, env={"YDC_API_KEY": "test-key"})

    assert seen["url"] == "https://ydc-index.io/v1/search"
    assert seen["params"] == {"query": "python pathlib", "count": 3}
    assert seen["headers"]["X-API-Key"] == "test-key"
    assert "**[1] pathlib docs**" in out
    assert "test-key" not in out


def test_keyed_rest_uses_process_env_key(monkeypatch):
    monkeypatch.setenv("YDC_API_KEY", "env-key")
    seen = {}

    def fake_get(url, params=None, headers=None, timeout=None):
        seen["key"] = headers["X-API-Key"]
        return FakeResponse(body=YOUCOM_PAYLOAD)

    monkeypatch.setattr(httpx, "get", fake_get)
    search.youcom_search("python pathlib")
    assert seen["key"] == "env-key"


# --- error handling -------------------------------------------------------


def test_http_error(monkeypatch):
    monkeypatch.setattr(httpx, "post", lambda *a, **kw: FakeResponse(status_code=429, body={}))
    out = search.youcom_search("python pathlib")
    assert out.startswith("ERR: You.com search returned HTTP 429")


def test_keyed_unauthorized(monkeypatch):
    monkeypatch.setattr(httpx, "get", lambda *a, **kw: FakeResponse(status_code=401, body={}))
    out = search.youcom_search("python pathlib", env={"YDC_API_KEY": "bad"})
    assert out.startswith("ERR: You.com search returned HTTP 401")


def test_timeout(monkeypatch):
    def raise_timeout(*a, **kw):
        raise httpx.TimeoutException("slow")

    monkeypatch.setattr(httpx, "post", raise_timeout)
    assert search.youcom_search("python pathlib") == "ERR: You.com search request timed out. Please try again."


def test_connect_error(monkeypatch):
    def raise_connect(*a, **kw):
        raise httpx.ConnectError("no route")

    monkeypatch.setattr(httpx, "post", raise_connect)
    assert search.youcom_search("python pathlib").startswith("ERR: Could not connect to You.com search")


def test_invalid_json(monkeypatch):
    monkeypatch.setattr(httpx, "post", lambda *a, **kw: FakeResponse(text="not json", body=None))
    out = search.youcom_search("python pathlib")
    assert out.startswith("ERR: You.com search failed:")


def test_empty_results(monkeypatch):
    monkeypatch.setattr(httpx, "post", lambda *a, **kw: FakeResponse(body=_mcp_result({"results": {"web": []}})))
    assert search.youcom_search("nothing here") == "### Search Results for: nothing here"


def test_empty_query():
    assert search.youcom_search("  ") == "ERR: query must not be empty."


# --- search_web atomic tool ----------------------------------------------


def test_search_web_tool_routes_to_youcom(monkeypatch):
    from tools.atomics import web

    monkeypatch.setenv("WEB_SEARCH_PROVIDER", "youcom")
    monkeypatch.setattr(httpx, "post", lambda *a, **kw: FakeResponse(body=_mcp_result(YOUCOM_PAYLOAD)))
    out = asyncio.run(web.search_web("python pathlib", max_results=2))
    assert "**[1] pathlib docs**" in out


def test_search_web_tool_defaults_to_tavily(monkeypatch):
    from middleware.config import g_config
    from tools.atomics import web

    if not g_config.is_loaded():
        g_config.load()
    monkeypatch.setitem(g_config.get_env(), "TAVILY_API_KEY", "")
    monkeypatch.setattr(httpx, "post", lambda *a, **kw: pytest.fail("no network expected"))
    out = asyncio.run(web.search_web("python pathlib"))
    assert out == "ERR: Missing TAVILY_API_KEY in config env."
