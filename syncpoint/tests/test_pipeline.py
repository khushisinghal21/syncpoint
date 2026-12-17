import pytest

from conftest import by_id, make, seed, source_tickets
from syncpoint import AuthError, SaaSClient, SimulatedCrash, SQLiteDestination, Pipeline


def test_wrong_api_key_is_rejected(app, server):
    client = SaaSClient(server.url, app.user, "wrong-key")
    with pytest.raises(AuthError):
        client.get("/api/v2/tickets", {"limit": 5})


def test_first_run_copies_every_object(app, server):
    seed(app, tickets=45, contacts=30)
    _, dest, pipe = make(app, server)
    job = pipe.run_job()
    assert job["kind"] == "historical"
    assert all(o["status"] == "Completed" for o in job["objects"].values())
    assert by_id(dest.rows("tickets")) == source_tickets(app)
    assert len(dest.rows("contacts")) == 30
    assert len(dest.rows("ticket_events")) == 45
    assert pipe.run_job()["kind"] == "incremental"


def test_rate_limit_saves_offset_and_next_run_resumes(app, server):
    seed(app, tickets=100)
    app.quota = 3                       # 3 requests per window, 5 pages of tickets
    client, dest, pipe = make(app, server)
    first = pipe.run_job()
    assert first["objects"]["tickets"]["status"] == "Deferred"
    assert first["objects"]["tickets"]["rows"] == 60          # partial data is kept
    assert dest.state("tickets")[1] == "Deferred"
    fetched_first = first["objects"]["tickets"]["rows"]

    app.new_window()
    second = pipe.run_job()
    assert second["kind"] == "historical"                     # historical continues
    assert second["objects"]["tickets"]["status"] == "Completed"
    # resumed from the saved offset: only the boundary second is read twice
    assert fetched_first + second["objects"]["tickets"]["rows"] <= 100 + 3
    assert by_id(dest.rows("tickets")) == source_tickets(app)


def test_restart_on_rate_limit_never_finishes_a_large_object(app, server):
    seed(app, tickets=600, per_second=10)  # 30 pages of tickets
    app.quota = 25
    _, dest_r, restart = make(app, server, on_rate_limit="restart")
    for _ in range(6):
        restart.run_job()
        app.new_window()
    assert dest_r.state("tickets")[1] == "Deferred"
    assert dest_r.rows("tickets") == []

    _, dest_d, defer = make(app, server)
    runs = 0
    while dest_d.state("ticket_events")[1] != "Completed":
        defer.run_job()
        app.new_window()
        runs += 1
    assert runs <= 4
    assert len(dest_d.rows("tickets")) == 600


def test_same_second_write_is_kept_with_lookback_and_lost_without(app, server):
    seed(app, tickets=10)
    _, dest_x, exclusive = make(app, server, cursor_mode="exclusive")
    _, dest_l, lookback = make(app, server, cursor_mode="lookback")
    exclusive.run_job()
    lookback.run_job()
    app.clock -= 1                      # a write lands in the second the last sync ended on
    late = app.add_ticket(subject="late write")
    app.tick(5)
    exclusive.run_job()
    lookback.run_job()
    assert late not in by_id(dest_x.rows("tickets"))
    assert late in by_id(dest_l.rows("tickets"))


def test_deep_offset_paging_skips_a_row_that_moves(app, server):
    seed(app, contacts=60, per_second=1)
    calls = {"n": 0}

    def touch_first_contact_after_first_page(a):
        calls["n"] += 1
        if calls["n"] == 3:             # contacts page 2 is about to be served
            a.tick()
            a.update_contact(1, name="renamed while syncing")

    _, dest_deep, deep = make(app, server, offset_paging="deep")
    app.on_request = touch_first_contact_after_first_page
    deep.run_job()
    app.on_request = None
    missing_deep = set(app.contacts) - set(by_id(dest_deep.rows("contacts")))

    calls["n"] = 0
    _, dest_re, reanchor = make(app, server, offset_paging="reanchor")
    app.on_request = touch_first_contact_after_first_page
    reanchor.run_job()
    app.on_request = None
    missing_re = set(app.contacts) - set(by_id(dest_re.rows("contacts")))

    assert missing_deep, "deep offsets should have skipped the shifted row"
    assert not missing_re


@pytest.mark.parametrize("atomic,expect_dupes", [(True, False), (False, True)])
def test_crash_between_load_and_offset(app, server, atomic, expect_dupes):
    seed(app, tickets=100)
    _, dest, pipe = make(app, server, atomic=atomic)
    commits = {"n": 0}

    def crash_on_third_events_page(obj):
        if obj == "ticket_events":
            commits["n"] += 1
            if commits["n"] == 3:
                raise SimulatedCrash()

    dest.crash_hook = crash_on_third_events_page
    with pytest.raises(SimulatedCrash):
        pipe.run_job()
    dest.crash_hook = None
    pipe.run_job()
    events = dest.rows("ticket_events")
    assert (len(events) > len(app.events)) == expect_dupes
    if not expect_dupes:
        assert len(events) == len(app.events)


def test_new_source_field_becomes_a_new_column(app, server):
    seed(app, tickets=5)
    _, dest, pipe = make(app, server)
    pipe.run_job()
    app.add_ticket_field("sla_breached", 0)
    app.update_ticket(2, sla_breached=1)
    app.tick()
    pipe.run_job()
    assert "sla_breached" in dest.table_columns("tickets")
    assert by_id(dest.rows("tickets"))[2]["sla_breached"] == 1
    assert ("tickets", "sla_breached") in dest.columns_added


def test_merge_keeps_one_row_per_key_and_append_keeps_every_event(app, server):
    seed(app, tickets=5)
    _, dest, pipe = make(app, server)
    pipe.run_job()
    for _ in range(3):
        app.update_ticket(1, status="pending")
        app.tick()
        pipe.run_job()
    assert len(dest.rows("tickets")) == 5
    assert len(dest.rows("ticket_events")) == len(app.events) == 8


def test_refresh_window_picks_up_a_backdated_edit(app, server):
    seed(app, tickets=20)
    _, dest_plain, plain = make(app, server)
    _, dest_ref, refresh = make(app, server, refresh_window=3600)
    plain.run_job()
    refresh.run_job()
    app.tick(60)
    app.update_ticket(3, status="closed", backdate=600)   # written with an old updated_at
    app.add_ticket()                                     # newer data moves the offset on
    app.tick()
    plain.run_job()
    refresh.run_job()
    assert by_id(dest_plain.rows("tickets"))[3]["status"] == "open"
    assert by_id(dest_ref.rows("tickets"))[3]["status"] == "closed"


def test_resync_retries_through_rate_limits(app, server):
    seed(app, tickets=100)
    _, dest, pipe = make(app, server)
    pipe.run_job()
    app.quota = 2
    app.new_window()
    result = pipe.resync(["tickets"])["objects"]["tickets"]
    assert result["status"] == "Completed"
    assert result["attempts"] == 3
    assert by_id(dest.rows("tickets")) == source_tickets(app)


def test_resync_gives_up_after_five_retries(app, server):
    seed(app, tickets=300, per_second=10)
    _, dest, pipe = make(app, server)
    app.quota = 2
    pipe.wait_for_window = lambda: None       # the window never resets
    result = pipe.resync(["tickets"])["objects"]["tickets"]
    assert result["status"] == "Deferred"
    assert result["attempts"] == 6


def test_server_errors_are_retried(app, server):
    seed(app, tickets=40)
    app.flaky_503 = 0.3
    _, dest, pipe = make(app, server)
    pipe.run_job()
    assert app.stats["503"] > 0
    assert by_id(dest.rows("tickets")) == source_tickets(app)
