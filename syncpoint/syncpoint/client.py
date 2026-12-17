"""HTTP client for a SaaS REST API with Basic Auth.

A 429 is raised as RateLimited so the pipeline can save its place and defer the object.
5xx responses are retried with exponential backoff; 401 is raised at once.
"""
from __future__ import annotations

import base64
import json
import time
from urllib.error import HTTPError
from urllib.parse import urlencode
from urllib.request import Request, urlopen


class RateLimited(Exception):
    def __init__(self, retry_after: int):
        super().__init__(f"rate limited, retry after {retry_after}s")
        self.retry_after = retry_after


class AuthError(Exception):
    pass


class SaaSClient:
    def __init__(self, base_url: str, user: str, api_key: str, max_retries: int = 3,
                 sleep=time.sleep, transport=None):
        token = base64.b64encode(f"{user}:{api_key}".encode()).decode()
        self.base = base_url.rstrip("/")
        self.headers = {"Authorization": f"Basic {token}", "Accept": "application/json"}
        self.max_retries = max_retries
        self.sleep = sleep
        self.transport = transport or self._http   # tests use real HTTP; eval may pass FakeHelpdesk
        self.requests = 0

    def get(self, path: str, params: dict) -> dict:
        params = {k: v for k, v in params.items() if v is not None}
        for attempt in range(self.max_retries + 1):
            self.requests += 1
            status, headers, body = self.transport(path, params, self.headers)
            if status == 200:
                return body
            if status == 429:
                raise RateLimited(int(headers.get("Retry-After", 60)))
            if status == 401:
                raise AuthError("the API rejected the credentials (HTTP 401)")
            if status >= 500 and attempt < self.max_retries:
                self.sleep(0.01 * 2 ** attempt)
                continue
            raise RuntimeError(f"GET {path} failed with HTTP {status}: {body}")
        raise AssertionError("unreachable")

    def _http(self, path, params, headers):
        url = f"{self.base}{path}?{urlencode(params)}"
        try:
            with urlopen(Request(url, headers=headers), timeout=10) as r:
                return r.status, dict(r.headers), json.loads(r.read())
        except HTTPError as e:
            body = e.read()
            return e.code, dict(e.headers), json.loads(body) if body else {}


def in_process(app):
    """Call a FakeHelpdesk directly, skipping the socket. Same status codes and bodies."""
    def transport(path, params, headers):
        return app.handle(path, {k: [str(v)] for k, v in params.items()}, headers)
    return transport
