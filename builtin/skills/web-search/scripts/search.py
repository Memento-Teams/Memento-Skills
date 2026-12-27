#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
"""Web search using Tavily API - returns LLM-friendly markdown.

An optional You.com provider can be enabled with WEB_SEARCH_PROVIDER=youcom.
"""

from __future__ import annotations

import json
import os

YOUCOM_PROVIDER_NAMES = {"youcom", "you.com", "you"}
YOUCOM_MCP_FREE_URL = "https://api.you.com/mcp/free"
YOUCOM_SEARCH_URL = "https://ydc-index.io/v1/search"
YOUCOM_TIMEOUT = 20.0


def _config_env() -> dict:
    """Return the config env dict, loading config on demand for CLI use."""
    try:
        from middleware.config import g_config

        if not g_config.is_loaded():
            try:
                g_config.load()
            except Exception:
                return {}
        return g_config.get_env() or {}
    except Exception:
        return {}


def _setting(name: str, env: dict | None = None) -> str:
    """Read a setting from config env first, then the process environment."""
    if env is None:
        env = _config_env()
    value = env.get(name)
    if value is None or str(value).strip() == "":
        value = os.environ.get(name)
    return str(value).strip() if value is not None else ""


def resolve_provider(env: dict | None = None) -> str:
    """Return the selected search provider: 'tavily' (default) or 'youcom'."""
    provider = _setting("WEB_SEARCH_PROVIDER", env).lower()
    if provider in YOUCOM_PROVIDER_NAMES:
        return "youcom"
    return provider or "tavily"


def tavily_search(
    query: str,
    *,
    search_depth: str = "basic",
    max_results: int = 3,
    include_raw_content: bool = False,
) -> str:
    """Search the web using Tavily API and return LLM-friendly markdown.

    Args:
        query: Search query (keep under 400 chars).
        search_depth: ultra-fast | fast | basic | advanced
        max_results: Maximum results (0-20).
        include_raw_content: Include full page content when available.
    """
    try:
        import httpx

        from middleware.config import g_config

        env = g_config.get_env()
        api_key = env.get("TAVILY_API_KEY")
        if not api_key:
            return (
                "ERR: Missing TAVILY_API_KEY in config env.\n"
                "To configure:\n"
                "  1. Get your API key at https://tavily.com\n"
                "  2. Add TAVILY_API_KEY to your config env settings"
            )

        payload = {
            "query": query,
            "search_depth": search_depth,
            "max_results": max_results,
            "include_raw_content": include_raw_content,
        }

        try:
            response = httpx.post(
                "https://api.tavily.com/search",
                json=payload,
                headers={"Authorization": f"Bearer {api_key}"},
                timeout=20.0,
            )
            response.raise_for_status()
        except httpx.TimeoutException:
            return "ERR: Tavily API request timed out. Please try again."
        except httpx.ConnectError as e:
            return f"ERR: Could not connect to Tavily API: {e}"
        except httpx.HTTPStatusError as e:
            return f"ERR: Tavily API returned HTTP {e.response.status_code}: {e}"

        try:
            data = response.json()
        except json.JSONDecodeError as e:
            return f"ERR: Failed to parse Tavily API response as JSON: {e}"

        results = data.get("results", [])
        lines = [f"### Search Results for: {query}", ""]
        for idx, res in enumerate(results, start=1):
            title = res.get("title") or "(no title)"
            url = res.get("url") or ""
            content = res.get("raw_content") if include_raw_content else res.get("content")
            snippet = (content or "").strip()
            if len(snippet) > 3000:
                snippet = snippet[:3000] + "..."
            lines.append(f"**[{idx}] {title}**")
            if url:
                lines.append(f"URL: {url}")
            if snippet:
                lines.append("Content:" if include_raw_content else "Snippet:")
                lines.append(snippet)
            lines.append("")

        return "\n".join(lines).strip()
    except ImportError:
        return "ERR: Missing dependencies. Please run: pip install httpx"
    except Exception as e:
        return f"ERR: tavily_search failed: {e}"


def _parse_mcp_body(response) -> dict:
    """Parse a JSON or server-sent-events JSON-RPC response body."""
    content_type = response.headers.get("content-type", "")
    text = response.text
    if "text/event-stream" in content_type or text.lstrip().startswith(("event:", "data:")):
        for line in text.splitlines():
            if line.startswith("data:"):
                return json.loads(line[len("data:"):].strip())
        raise ValueError("no data event in MCP response")
    return json.loads(text)


def _youcom_mcp_search(httpx, query: str, count: int) -> dict:
    """Call you-search on the keyless You.com MCP endpoint."""
    payload = {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "tools/call",
        "params": {
            "name": "you-search",
            "arguments": {"query": query, "count": count},
        },
    }
    response = httpx.post(
        YOUCOM_MCP_FREE_URL,
        json=payload,
        headers={
            "Accept": "application/json, text/event-stream",
            "Content-Type": "application/json",
        },
        timeout=YOUCOM_TIMEOUT,
    )
    response.raise_for_status()
    body = _parse_mcp_body(response)
    if "error" in body:
        message = (body.get("error") or {}).get("message", body["error"])
        raise ValueError(f"MCP error: {message}")
    result = body.get("result") or {}
    content = result.get("content") or []
    text = next((c.get("text", "") for c in content if c.get("type") == "text"), "")
    if result.get("isError"):
        raise ValueError(f"MCP tool error: {text or 'unknown error'}")
    return json.loads(text) if text else {}


def _youcom_rest_search(httpx, query: str, count: int, api_key: str) -> dict:
    """Call the keyed You.com Search API."""
    response = httpx.get(
        YOUCOM_SEARCH_URL,
        params={"query": query, "count": count},
        headers={"X-API-Key": api_key, "Accept": "application/json"},
        timeout=YOUCOM_TIMEOUT,
    )
    response.raise_for_status()
    return response.json()


def _format_youcom_results(query: str, data: dict, max_results: int) -> str:
    results = data.get("results") or {}
    items = [*(results.get("web") or []), *(results.get("news") or [])]
    items = items[:max_results] if max_results > 0 else items

    lines = [f"### Search Results for: {query}", ""]
    for idx, res in enumerate(items, start=1):
        title = res.get("title") or "(no title)"
        url = res.get("url") or ""
        snippets = [s for s in (res.get("snippets") or []) if s]
        snippet = ("\n".join(snippets) if snippets else (res.get("description") or "")).strip()
        if len(snippet) > 3000:
            snippet = snippet[:3000] + "..."
        lines.append(f"**[{idx}] {title}**")
        if url:
            lines.append(f"URL: {url}")
        if snippet:
            lines.append("Snippet:")
            lines.append(snippet)
        lines.append("")
    return "\n".join(lines).strip()


def youcom_search(
    query: str,
    *,
    max_results: int = 3,
    env: dict | None = None,
) -> str:
    """Search the web using You.com and return LLM-friendly markdown.

    Uses the keyed Search API when YDC_API_KEY is set, otherwise the keyless
    You.com MCP endpoint.
    """
    try:
        import httpx

        if not query or not query.strip():
            return "ERR: query must not be empty."

        api_key = _setting("YDC_API_KEY", env)
        count = max(1, min(int(max_results), 20)) if max_results else 3

        try:
            if api_key:
                data = _youcom_rest_search(httpx, query, count, api_key)
            else:
                data = _youcom_mcp_search(httpx, query, count)
        except httpx.TimeoutException:
            return "ERR: You.com search request timed out. Please try again."
        except httpx.ConnectError as e:
            return f"ERR: Could not connect to You.com search: {e}"
        except httpx.HTTPStatusError as e:
            return f"ERR: You.com search returned HTTP {e.response.status_code}: {e}"
        except (json.JSONDecodeError, ValueError) as e:
            return f"ERR: You.com search failed: {e}"

        if not isinstance(data, dict):
            return "ERR: You.com search returned an unexpected response."
        return _format_youcom_results(query, data, count)
    except ImportError:
        return "ERR: Missing dependencies. Please run: pip install httpx"
    except Exception as e:
        return f"ERR: youcom_search failed: {e}"


def web_search(
    query: str,
    *,
    search_depth: str = "basic",
    max_results: int = 3,
    include_raw_content: bool = False,
) -> str:
    """Dispatch to the configured search provider (Tavily by default)."""
    provider = resolve_provider()
    if provider == "youcom":
        return youcom_search(query, max_results=max_results)
    if provider != "tavily":
        return (
            f"ERR: Unknown WEB_SEARCH_PROVIDER '{provider}'. "
            "Supported values: tavily, youcom."
        )
    return tavily_search(
        query,
        search_depth=search_depth,
        max_results=max_results,
        include_raw_content=include_raw_content,
    )


if __name__ == "__main__":
    import sys

    if len(sys.argv) < 2:
        print("Usage: search.py <query> [max_results]")
        sys.exit(1)

    query = sys.argv[1]
    try:
        max_results = int(sys.argv[2]) if len(sys.argv) > 2 else 3
    except ValueError:
        print(f"ERR: max_results must be an integer, got: {sys.argv[2]}", file=sys.stderr)
        sys.exit(1)

    output = web_search(query, max_results=max_results)
    print(output)
