"""Short walkthrough over real HTTP: rate limits, resume, a new field, a backdated edit.

Run:  python demo.py
"""
import os

from syncpoint import FakeHelpdesk, FakeServer, Pipeline, ReadOptions, SaaSClient, SQLiteDestination

app = FakeHelpdesk(quota=12)                     # 12 requests per rate-limit window
for i in range(200):
    app.add_ticket()
    if i % 3 == 2:
        app.tick()
for i in range(60):
    app.add_contact()
    if i % 3 == 2:
        app.tick()
for i in range(150):
    app.update_ticket(i % 200 + 1, status="pending")
    if i % 4 == 3:
        app.tick()
app.tick(60)


def show(label, job):
    objs = ", ".join(f"{n} {o['status']} +{o['rows']}" for n, o in job["objects"].items())
    extra = ""
    if job.get("refresh"):
        extra = " | refresh: " + ", ".join(f"{n} {o['status']} +{o['rows']}"
                                           for n, o in job["refresh"].items())
    print(f"{label:<10} {job['kind']:<12} {job['requests']:>2} req | {objs}{extra}")


if os.path.exists("demo.db"):
    os.remove("demo.db")
with FakeServer(app) as server:
    client = SaaSClient(server.url, "khushi", "test-key")
    dest = SQLiteDestination("demo.db")
    pipe = Pipeline(client, dest, options=ReadOptions(refresh_window=3600))

    n = 0
    while True:
        n += 1
        job = pipe.run_job()
        show(f"job {n}", job)
        if job["rate_limited"]:
            print(f"{'':10} hit HTTP 429; saved offsets: "
                  + ", ".join(f"{o.name}={dest.state(o.name)[0]}" for o in pipe.objects))
        app.new_window()
        app.tick(300)
        if job["kind"] == "incremental" and not job["rate_limited"]:
            break

    print("\nThe source adds a field, and an agent edit is stamped 25 minutes in the past.")
    app.add_ticket_field("sla_breached", 0)
    app.update_ticket(7, sla_breached=1)
    app.add_ticket(subject="new ticket")
    app.tick()
    app.update_ticket(9, status="closed", backdate=1500)
    n += 1
    show(f"job {n}", pipe.run_job())
    t = {r["id"]: r for r in dest.rows("tickets")}
    print(f"{'':10} new column: {dest.columns_added}, ticket 7 sla_breached={t[7]['sla_breached']}, "
          f"ticket 9 status={t[9]['status']}")
    print(f"{'':10} rows: tickets {len(t)}/{len(app.tickets)}, contacts "
          f"{len(dest.rows('contacts'))}/{len(app.contacts)}, events "
          f"{len(dest.rows('ticket_events'))}/{len(app.events)}; API answered "
          f"{app.stats['rate_limited']} requests with 429")
os.remove("demo.db")
