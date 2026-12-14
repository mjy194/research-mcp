"""Opt-in Basic Memory searches against one operator-selected published project."""
import http.client
import json
import os
import re
import time
from queue import Queue
from threading import Lock, Thread
from urllib.parse import urlsplit

from .files import json_object

MAX_REPLY = 128 * 1024
VERSION = "2025-11-25"


def response_object(reply, request_id):
    if reply.headers.get_content_type() == "text/event-stream":
        remaining = MAX_REPLY
        lines = []
        while remaining > 0:
            line = reply.readline(remaining + 1)
            remaining -= len(line)
            if remaining < 0 or not line:
                break
            if line.startswith(b"data:"):
                lines.append(line[5:].strip())
            elif not line.strip() and lines:
                data = json_object(b"\n".join(lines))
                if data.get("id") == request_id:
                    return data
                lines.clear()
        raise ValueError("incomplete or oversized response")
    data = reply.read(MAX_REPLY + 1)
    if len(data) > MAX_REPLY:
        raise ValueError("oversized response")
    return json_object(data)


class PublishedSearch:
    """No URL, auth token, or project supplied by tool callers. No redirect handling."""

    def __init__(self, url, project):
        endpoint = urlsplit(url)
        if (endpoint.scheme != "https" or not endpoint.hostname or endpoint.username is not None
                or endpoint.password is not None or endpoint.query or endpoint.fragment
                or any(ord(c) <= 32 for c in url)):
            raise ValueError("use an HTTPS endpoint without credentials, query or fragment")
        if not re.fullmatch(r"[\w.-]{1,128}", project) or project in (".", ".."):
            raise ValueError("configure one dedicated published project")
        self.host, self.port = endpoint.hostname, endpoint.port
        self.path, self.project = endpoint.path or "/", project
        self._busy = Lock()

    def search(self, query, limit):
        # Socket timeouts alone cannot bound name resolution or a slow stream.
        # Only one worker may remain in flight after the caller times out.
        if not self._busy.acquire(blocking=False):
            raise TimeoutError
        responses = Queue(maxsize=1)

        def worker():
            try:
                result = self._search(query, limit)
            except Exception:
                result = None
            finally:
                self._busy.release()
            responses.put(result)

        Thread(target=worker, daemon=True).start()
        result = responses.get(timeout=6)
        if result is None:
            raise ValueError("search unavailable")
        return result

    def _search(self, query, limit):
        if "memory://" in query.lower():
            raise ValueError("expected search terms, not a project URI")
        deadline = time.monotonic() + 6
        headers = {"Content-Type": "application/json", "Accept": "application/json, text/event-stream"}
        token = os.environ.get("RESEARCHMCP_BM_TOKEN")
        if token:
            headers["Authorization"] = f"Bearer {token}"

        def send(method, params, request_id=None):
            budget = deadline - time.monotonic()
            if budget <= 0:
                raise TimeoutError
            connection = http.client.HTTPSConnection(self.host, self.port, timeout=min(2, budget))
            message = {"jsonrpc": "2.0", "method": method, "params": params}
            if request_id is not None:
                message["id"] = request_id
            try:
                connection.request("POST", self.path, json.dumps(message).encode(), headers.copy())
                with connection.getresponse() as response:
                    if response.status not in (200, 202):
                        raise ValueError("search unavailable")
                    if request_id is None:
                        return
                    body = response_object(response, request_id)
                    if (body.get("jsonrpc") != "2.0" or body.get("id") != request_id
                            or "error" in body or not isinstance(body.get("result"), dict)):
                        raise ValueError("unexpected reply")
                    session = response.headers.get("Mcp-Session-Id")
                    if method == "initialize" and session:
                        if not re.fullmatch(r"[!-~]{1,512}", session):
                            raise ValueError("invalid session identifier")
                        headers["Mcp-Session-Id"] = session
                    return body["result"]
            finally:
                connection.close()

        init = send("initialize", {"protocolVersion": VERSION, "capabilities": {},
                                   "clientInfo": {"name": "researchmcp", "version": "0.1.0"}}, 1)
        version = init.get("protocolVersion")
        if version not in (VERSION, "2025-06-18", "2025-03-26"):
            raise ValueError("incompatible protocol")
        headers["MCP-Protocol-Version"] = version
        send("notifications/initialized", {})
        result = send("tools/call", {"name": "bm_search", "arguments": {
            "query": query, "project": self.project, "page_size": limit,
            "compact": True, "output_format": "json"}}, 2)
        if result.get("isError"):
            raise ValueError("search failed")
        content = result.get("structuredContent")
        if not isinstance(content, dict):
            content = json_object(result["content"][0]["text"])
        if not isinstance(content.get("results"), list):
            raise ValueError("unexpected search results")
        return [
            {key: row[key][:180] for key in ("title", "permalink") if isinstance(row.get(key), str)}
            for row in content["results"][:limit] if isinstance(row, dict)
        ]
