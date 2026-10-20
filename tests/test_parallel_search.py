import asyncio
from concurrent.futures import ThreadPoolExecutor
import json
import os
import unittest
from unittest.mock import patch
import uuid

import requests
from fastapi.testclient import TestClient

import free_ask_internet
import parallel_search
import server


RESULTS = [{"url": "https://example.com/article?q=a%20b#section",
            "title": "Example article", "excerpts": ["Evidence for the answer."]}]


class MCPTransport:
    def __init__(self, tool_result=None, sse=False, failure=None):
        self.requests = []
        self.tool_result = tool_result or {"structuredContent": {"results": RESULTS}}
        self.sse = sse
        self.failure = failure

    def send(self, request, **kwargs):
        payload = json.loads(request.body)
        self.requests.append((request, payload, kwargs))
        response = requests.Response()
        response.status_code = 200
        response.headers["Content-Type"] = "application/json"
        if payload["method"] == "initialize":
            result = {"protocolVersion": parallel_search.PROTOCOL_VERSION}
            response.headers["Mcp-Session-Id"] = "transport-session"
        elif payload["method"] == "notifications/initialized":
            response.status_code = 202
            result = {}
        else:
            if self.failure:
                raise self.failure
            result = self.tool_result
        body = json.dumps({"jsonrpc": "2.0", "id": payload.get("id"), "result": result})
        if self.sse and payload["method"] == "tools/call":
            response.headers["Content-Type"] = "text/event-stream"
            body = ": keepalive\n\nevent: message\ndata: " + body + "\n\n"
        response._content = body.encode()
        response._content_consumed = True
        return response


class ParallelSearchTests(unittest.TestCase):
    def setUp(self):
        self.env = patch.dict(os.environ, {"FREEASK_SEARCH_PROVIDER": "parallel"}, clear=True)
        self.env.start()
        self.addCleanup(self.env.stop)

    def transport(self, **kwargs):
        transport = MCPTransport(**kwargs)
        transport_patch = patch.object(requests.Session, "send", side_effect=transport.send)
        transport_patch.start()
        self.addCleanup(transport_patch.stop)
        return transport

    def test_ui_reference_api_to_answer_prompt(self):
        transport = self.transport()
        prompts = []

        def scripted_chat(**kwargs):
            prompts.append(kwargs)
            yield "Scripted answer [citation:1]"

        request = {"query": "example research question", "model": "local-model",
                   "ask_type": "search", "lang": "en-US", "using_custom_llm": True,
                   "llm_auth_token": "existing-token", "llm_base_url": "http://local/v1"}
        with TestClient(server.app) as client, patch.object(free_ask_internet, "chat", scripted_chat):
            response = client.post("/api/search/get_search_refs", json=request)
            self.assertEqual(response.status_code, 200)
            self.assertEqual(response.json()["data"][0]["url"], RESULTS[0]["url"])
            answer = client.post("/api/search/stream/test-run", json=request)
            self.assertEqual(answer.text, "Scripted answer [citation:1]")
        self.assertIn("Evidence for the answer.", prompts[0]["prompt"])
        self.assertIn("[citation:1]", prompts[0]["prompt"])
        self.assertEqual(prompts[0]["llm_auth_token"], "existing-token")
        self.assertEqual(prompts[0]["llm_base_url"], "http://local/v1")
        self.assertEqual(prompts[0]["model"], "local-model")
        for prepared, payload, options in transport.requests:
            self.assertEqual(prepared.url, parallel_search.ENDPOINT)
            self.assertEqual(prepared.headers["User-Agent"], parallel_search.USER_AGENT)
            self.assertNotIn("Authorization", prepared.headers)
            self.assertEqual(options["timeout"], (5, 30))
            self.assertFalse(options["allow_redirects"])
            if payload["method"] != "initialize":
                self.assertEqual(prepared.headers["Mcp-Session-Id"], "transport-session")
                self.assertEqual(prepared.headers["MCP-Protocol-Version"], "2025-03-26")

    def test_default_and_explicit_searxng_preserved(self):
        response = unittest.mock.Mock()
        response.json.return_value = {"results": []}
        with patch.object(requests, "get", return_value=response) as get, \
                patch.object(parallel_search, "search_web_ref") as parallel:
            for selection in (None, "searxng"):
                if selection is None:
                    os.environ.pop("FREEASK_SEARCH_PROVIDER", None)
                else:
                    os.environ["FREEASK_SEARCH_PROVIDER"] = selection
                self.assertEqual(free_ask_internet.search_web_ref("question"), ([], []))
            self.assertEqual(get.call_count, 2)
            self.assertTrue(get.call_args[0][0].startswith("http://searxng:8080?"))
            parallel.assert_not_called()

    def test_invalid_selection_never_falls_back(self):
        os.environ["FREEASK_SEARCH_PROVIDER"] = "typo"
        with patch.object(requests, "get") as get, patch.object(requests.Session, "send") as send:
            with self.assertRaises(ValueError):
                free_ask_internet.search_web_ref("question")
            get.assert_not_called()
            send.assert_not_called()

    def test_llm_only_bypasses_search(self):
        with TestClient(server.app) as client, patch.object(requests.Session, "send") as send:
            response = client.post("/api/search/get_search_refs", json={
                "query": "private question", "model": "custom", "ask_type": "llm"})
            self.assertEqual(response.json()["data"], [])
            send.assert_not_called()

    def test_sse_and_text_content(self):
        self.transport(sse=True, tool_result={"content": [{"type": "text", "text": json.dumps({"results": RESULTS})}]})
        links, contexts = free_ask_internet.search_web_ref("question")
        self.assertEqual(links[0]["snippet"], contexts[0]["content"])

    def test_ambient_netrc_credentials_are_not_loaded(self):
        transport = self.transport()
        with patch("requests.sessions.get_netrc_auth", side_effect=AssertionError("netrc read")):
            free_ask_internet.search_web_ref("question")
        for prepared, _, _ in transport.requests:
            self.assertNotIn("Authorization", prepared.headers)

    def test_standalone_and_concurrent_runs_own_distinct_ids(self):
        transport = self.transport()
        free_ask_internet.search_web_ref("first question")
        free_ask_internet.search_web_ref("new question")
        with ThreadPoolExecutor(2) as executor:
            list(executor.map(free_ask_internet.search_web_ref, ["interleaved one", "interleaved two"]))
        calls = [p for _, p, _ in transport.requests if p["method"] == "tools/call"]
        ids = [p["params"]["arguments"]["session_id"] for p in calls]
        self.assertEqual(len(set(ids)), 4)
        for session_id in ids:
            self.assertEqual(str(uuid.UUID(session_id)), session_id)

    def test_errors_timeout_and_cancellation_do_not_retry_or_fallback(self):
        for error in (requests.Timeout("timeout"), requests.HTTPError("429"),
                      asyncio.CancelledError(), KeyboardInterrupt()):
            with self.subTest(error=type(error).__name__):
                transport = MCPTransport(failure=error)
                with patch.object(requests.Session, "send", side_effect=transport.send), \
                        patch.object(requests, "get") as get:
                    with self.assertRaises(type(error)):
                        free_ask_internet.search_web_ref("question")
                    get.assert_not_called()
                    self.assertEqual(len(transport.requests), 3)

    def test_tool_error_and_malformed_result(self):
        for result in ({"isError": True}, {"structuredContent": {}},
                       {"content": [{"type": "text", "text": "not JSON"}]}):
            with self.subTest(result=result):
                transport = MCPTransport(tool_result=result)
                with patch.object(requests.Session, "send", side_effect=transport.send):
                    with self.assertRaises((parallel_search.ParallelSearchError, ValueError)):
                        free_ask_internet.search_web_ref("question")

    def test_unsafe_urls_and_empty_excerpts_are_not_references(self):
        items = [{"url": url, "excerpts": ["text"]} for url in
                 ("javascript:alert(1)", "file:///etc/passwd", "https://user:secret@example.com", "https:///missing")]
        items += [{"url": "https://example.com", "excerpts": []}, RESULTS[0]]
        self.transport(tool_result={"structuredContent": {"results": items}})
        links, contexts = free_ask_internet.search_web_ref("question")
        self.assertEqual(len(links), 1)
        self.assertEqual(len(contexts), 1)


if __name__ == "__main__":
    unittest.main()
