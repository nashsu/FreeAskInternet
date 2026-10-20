"""Optional anonymous Parallel Search MCP backend (Streamable HTTP)."""

import json
import uuid
from urllib.parse import urlparse

import requests


ENDPOINT = "https://search.parallel.ai/mcp"
USER_AGENT = "FreeAskInternet/ParallelSearch (+https://github.com/nashsu/FreeAskInternet)"
PROTOCOL_VERSION = "2025-03-26"
TIMEOUT = (5, 30)
MAX_RESPONSE_BYTES = 2 * 1024 * 1024


class ParallelSearchError(RuntimeError):
    pass


class _AnonymousAuth(requests.auth.AuthBase):
    def __call__(self, request):
        # Prevent requests from picking up unrelated credentials from ~/.netrc.
        return request


class _SearchRun:
    """One standalone question, never a shared client or conversation cache."""

    def __init__(self, http):
        self.http = http
        self.session_id = str(uuid.uuid4())
        self.request_id = 0

    def rpc(self, method, params=None, notification=False):
        self.request_id += 1
        payload = {"jsonrpc": "2.0", "method": method}
        if not notification:
            payload["id"] = self.request_id
        if params is not None:
            payload["params"] = params
        with self.http.post(ENDPOINT, json=payload, timeout=TIMEOUT,
                            stream=True, allow_redirects=False, auth=_AnonymousAuth()) as response:
            response.raise_for_status()
            if response.status_code not in (200, 202, 204):
                raise ParallelSearchError("Unexpected MCP HTTP response")
            if notification:
                return None
            transport_id = response.headers.get("Mcp-Session-Id")
            if transport_id:
                self.http.headers["Mcp-Session-Id"] = transport_id
            if "text/event-stream" in response.headers.get("Content-Type", ""):
                data = []
                size = 0
                for line in response.iter_lines():
                    size += len(line)
                    if size > MAX_RESPONSE_BYTES:
                        raise ParallelSearchError("MCP response is too large")
                    if line.startswith(b"data:"):
                        data.append(line[5:].lstrip())
                    elif not line and data:
                        message = json.loads(b"\n".join(data))
                        data = []
                        if message.get("id") == payload["id"]:
                            break
                else:
                    raise ParallelSearchError("MCP stream ended without a response")
            else:
                chunks = []
                size = 0
                for chunk in response.iter_content(65536):
                    size += len(chunk)
                    if size > MAX_RESPONSE_BYTES:
                        raise ParallelSearchError("MCP response is too large")
                    chunks.append(chunk)
                message = json.loads(b"".join(chunks))
            if message.get("id") != payload["id"] or "error" in message:
                raise ParallelSearchError("Parallel MCP request failed")
            result = message.get("result")
            if not isinstance(result, dict):
                raise ParallelSearchError("Invalid MCP result")
            return result

    def search(self, query):
        initialized = self.rpc("initialize", {
            "protocolVersion": PROTOCOL_VERSION,
            "capabilities": {},
            "clientInfo": {"name": "FreeAskInternet", "version": "1.0"},
        })
        if initialized.get("protocolVersion") != PROTOCOL_VERSION:
            raise ParallelSearchError("Unsupported MCP protocol version")
        self.http.headers["MCP-Protocol-Version"] = PROTOCOL_VERSION
        self.rpc("notifications/initialized", notification=True)
        result = self.rpc("tools/call", {
            "name": "web_search",
            "arguments": {"objective": query, "search_queries": [query],
                          "session_id": self.session_id},
        })
        if result.get("isError"):
            raise ParallelSearchError("Parallel search failed; check service availability or usage limits")
        content = result.get("structuredContent")
        if content is None:
            # MCP servers may provide JSON in a text content block instead.
            for block in result.get("content", []):
                if block.get("type") == "text":
                    content = json.loads(block["text"])
                    break
        if not isinstance(content, dict) or not isinstance(content.get("results"), list):
            raise ParallelSearchError("Invalid Parallel search results")
        return content["results"]


def search_web_ref(query):
    """Return the existing (reference links, prompt contexts) contract.

    The UI supplies standalone questions, without a conversation identifier.
    Each call owns one opaque research-run ID; there are no automatic retries.
    Search excerpts are used directly, without fetching every result page.
    """
    with requests.Session() as http:
        http.headers.update({"User-Agent": USER_AGENT,
                             "Accept": "application/json, text/event-stream"})
        results = _SearchRun(http).search(query)
    links, contexts = [], []
    for item in results[:9]:
        url = item.get("url", "")
        parsed = urlparse(url)
        if parsed.scheme not in ("http", "https") or not parsed.hostname or parsed.username or parsed.password:
            continue
        excerpt = "\n\n".join(item.get("excerpts") or [])
        if not excerpt:
            continue
        links.append({"site_name": parsed.hostname,
                      "icon_url": "{}://{}/favicon.ico".format(parsed.scheme, parsed.netloc),
                      "title": item.get("title") or parsed.hostname,
                      "url": url, "snippet": excerpt})
        contexts.append({"url": url, "content": excerpt, "length": len(excerpt)})
    return links, contexts
