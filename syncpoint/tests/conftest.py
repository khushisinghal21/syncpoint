import os
import sys

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from syncpoint import (FakeHelpdesk, FakeServer, Pipeline, ReadOptions, SaaSClient,  # noqa: E402
                       SQLiteDestination)


@pytest.fixture
def app():
    return FakeHelpdesk()


@pytest.fixture
def server(app):
    with FakeServer(app) as s:
        yield s


def seed(app, tickets=0, contacts=0, per_second=3):
    """Create records, a few per clock second, so updated_at values repeat."""
    for i in range(tickets):
        app.add_ticket()
        if i % per_second == per_second - 1:
            app.tick()
    for i in range(contacts):
        app.add_contact()
        if i % per_second == per_second - 1:
            app.tick()
    app.tick()


def make(app, server, atomic=True, **opts):
    client = SaaSClient(server.url, app.user, app.api_key, sleep=lambda s: None)
    dest = SQLiteDestination(atomic=atomic)
    on_rl = opts.pop("on_rate_limit", "defer")
    pipe = Pipeline(client, dest, options=ReadOptions(**opts), on_rate_limit=on_rl,
                    wait_for_window=app.new_window)
    return client, dest, pipe


def by_id(rows):
    return {r["id"]: r for r in rows}


def source_tickets(app):
    from syncpoint.fake_saas import iso
    return {t: dict(r, updated_at=iso(r["updated_at"])) for t, r in app.tickets.items()}
