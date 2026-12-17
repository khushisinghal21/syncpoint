"""A small helpdesk SaaS API to sync from, with the behaviour that makes connectors hard.

It runs locally (no network needed) and serves three objects:

* tickets        keyset (cursor) pagination, ``updated_since`` filter, primary key ``id``
* contacts       offset/limit pagination, ``updated_since`` filter, primary key ``id``
* ticket_events  append-only log with no primary key, paged by position

It enforces HTTP Basic Auth, a request quota per rate-limit window (HTTP 429 with
Retry-After once the quota is used up), optional random 503s, and a coarse clock
(one-second resolution), so several writes can share the same ``updated_at``.
A hook can mutate data while a sync is reading it.
"""
from __future__ import annotations

import base64
import json
import random
import threading
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

EPOCH = 1_797_000_000  # 2026-12-14T13:20:00Z


def iso(t: int) -> str:
    return datetime.fromtimestamp(t, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def parse_iso(s: str) -> int:
    return int(datetime.strptime(s, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc).timestamp())


def _enc(obj) -> str:
    return base64.urlsafe_b64encode(json.dumps(obj).encode()).decode()


def _dec(s: str):
    return json.loads(base64.urlsafe_b64decode(s.encode()))


class FakeHelpdesk:
    def __init__(self, user="khushi", api_key="test-key", quota=None, flaky_503=0.0, seed=0):
        self.lock = threading.RLock()
        self.user, self.api_key = user, api_key
        self.quota = quota            # requests allowed per window; None means unlimited
        self.used = 0                 # requests used in the current window
        self.flaky_503 = flaky_503    # chance that a request fails with 503
        self.rng = random.Random(seed)
        self.clock = EPOCH
        self.tickets: dict[int, dict] = {}
        self.contacts: dict[int, dict] = {}
        self.events: list[dict] = []
        self.ticket_extra_fields: dict[str, object] = {}
        self.next_ticket = 1
        self.next_contact = 1
        self.stats = {"requests": 0, "rate_limited": 0, "unauthorized": 0, "503": 0}
        self.on_request = None        # optional callable(self), runs before each request is served

    # ---------------------------------------------------------------- time and quota
    def tick(self, seconds: int = 1):
        with self.lock:
            self.clock += seconds

    def new_window(self):
        """Start the next rate-limit window (in production: the next minute or hour)."""
        with self.lock:
            self.used = 0

    # ---------------------------------------------------------------- writes
    def add_ticket(self, **fields) -> int:
        with self.lock:
            tid = self.next_ticket
            self.next_ticket += 1
            row = {"id": tid, "subject": f"Ticket {tid}", "status": "open", "priority": "normal",
                   "contact_id": None, "updated_at": self.clock}
            row.update(self.ticket_extra_fields)
            row.update(fields)
            self.tickets[tid] = row
            self._event(tid, "created")
            return tid

    def update_ticket(self, tid: int, backdate: int = 0, **fields):
        """Change a ticket. ``backdate`` > 0 writes an updated_at in the past, as some
        SaaS apps do for imported or recalculated records."""
        with self.lock:
            row = self.tickets[tid]
            for k, v in self.ticket_extra_fields.items():
                row.setdefault(k, v)
            row.update(fields)
            row["updated_at"] = self.clock - backdate
            self._event(tid, "updated")

    def add_contact(self, **fields) -> int:
        with self.lock:
            cid = self.next_contact
            self.next_contact += 1
            row = {"id": cid, "name": f"Contact {cid}", "email": f"c{cid}@example.com",
                   "updated_at": self.clock}
            row.update(fields)
            self.contacts[cid] = row
            return cid

    def update_contact(self, cid: int, **fields):
        with self.lock:
            self.contacts[cid].update(fields)
            self.contacts[cid]["updated_at"] = self.clock

    def add_ticket_field(self, name: str, default):
        """Schema change in the source: tickets written from now on carry a new field."""
        with self.lock:
            self.ticket_extra_fields[name] = default

    def _event(self, tid: int, kind: str):
        self.events.append({"ticket_id": tid, "kind": kind, "at": self.clock})

    # ---------------------------------------------------------------- request handling
    def handle(self, path: str, query: dict, headers: dict):
        """Return (status, extra_headers, body_dict). Shared by the HTTP server."""
        if self.on_request:
            self.on_request(self)
        with self.lock:
            self.stats["requests"] += 1
            if not self._authorized(headers.get("Authorization", "")):
                self.stats["unauthorized"] += 1
                return 401, {}, {"error": "invalid credentials"}
            if self.quota is not None and self.used >= self.quota:
                self.stats["rate_limited"] += 1
                return 429, {"Retry-After": "60"}, {"error": "rate limit exceeded"}
            self.used += 1
            if self.flaky_503 and self.rng.random() < self.flaky_503:
                self.stats["503"] += 1
                return 503, {}, {"error": "temporarily unavailable"}
            q = {k: v[0] for k, v in query.items()}
            limit = max(1, min(int(q.get("limit", 50)), 100))
            if path == "/api/v2/tickets":
                return 200, {}, self._list_tickets(q, limit)
            if path == "/api/v2/contacts":
                return 200, {}, self._list_contacts(q, limit)
            if path == "/api/v2/ticket_events":
                return 200, {}, self._list_events(q, limit)
            return 404, {}, {"error": "not found"}

    def _authorized(self, header: str) -> bool:
        if not header.startswith("Basic "):
            return False
        try:
            user, _, key = base64.b64decode(header[6:]).decode().partition(":")
        except Exception:
            return False
        return user == self.user and key == self.api_key

    @staticmethod
    def _since(q) -> int:
        return parse_iso(q["updated_since"]) if q.get("updated_since") else 0

    def _list_tickets(self, q, limit):
        since = self._since(q)
        rows = sorted((r for r in self.tickets.values() if r["updated_at"] >= since),
                      key=lambda r: (r["updated_at"], r["id"]))
        if q.get("cursor"):
            after = tuple(_dec(q["cursor"]))
            rows = [r for r in rows if (r["updated_at"], r["id"]) > after]
        page = rows[:limit]
        nxt = _enc([page[-1]["updated_at"], page[-1]["id"]]) if len(rows) > limit else None
        return {"tickets": [self._out(r) for r in page], "next_cursor": nxt}

    def _list_contacts(self, q, limit):
        since = self._since(q)
        offset = int(q.get("offset", 0))
        rows = sorted((r for r in self.contacts.values() if r["updated_at"] >= since),
                      key=lambda r: (r["updated_at"], r["id"]))
        page = rows[offset:offset + limit]
        return {"contacts": [self._out(r) for r in page], "has_more": offset + limit < len(rows)}

    def _list_events(self, q, limit):
        start = int(q.get("position", 0))
        page = self.events[start:start + limit]
        return {"events": [dict(e, at=iso(e["at"])) for e in page],
                "next_position": start + len(page)}

    @staticmethod
    def _out(row):
        return dict(row, updated_at=iso(row["updated_at"]))


class _Handler(BaseHTTPRequestHandler):
    app: FakeHelpdesk = None

    def do_GET(self):
        url = urlparse(self.path)
        status, extra, body = self.app.handle(url.path, parse_qs(url.query), dict(self.headers))
        data = json.dumps(body).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        for k, v in extra.items():
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(data)

    def log_message(self, *args):
        pass


class FakeServer:
    """Runs a FakeHelpdesk on 127.0.0.1 on a free port, in a background thread."""

    def __init__(self, app: FakeHelpdesk):
        handler = type("Handler", (_Handler,), {"app": app})
        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), handler)
        self.url = f"http://127.0.0.1:{self.httpd.server_address[1]}"
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)

    def __enter__(self):
        self.thread.start()
        return self

    def __exit__(self, *exc):
        self.httpd.shutdown()
        self.httpd.server_close()
