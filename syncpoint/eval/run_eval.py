"""Randomised end-to-end check: does the destination match the source after a messy week?

Each trial seeds a helpdesk, then runs scheduled sync jobs while the source keeps
changing underneath them:

* writes land during the sync, several per clock second (ties on updated_at)
* the account has a request quota per window, so big objects hit HTTP 429
* about 2% of page commits "crash" (the process dies before or after saving)
* some edits are written with an old updated_at (backdated, up to 30 minutes)
* a new field appears on tickets halfway through
* about 3% of requests fail with 503

After the scheduled jobs, the source goes quiet and jobs keep running until every
object is caught up (or 40 jobs pass). Then every row is compared with the source.

Each variant switches off one idea, so its effect shows on its own.

Run:  python eval/run_eval.py --trials 100
"""
from __future__ import annotations

import argparse
import json
import os
import random
import sys
from collections import Counter

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from syncpoint import (FakeHelpdesk, Pipeline, ReadOptions, SaaSClient, SimulatedCrash,  # noqa: E402
                       SQLiteDestination, in_process)
from syncpoint.fake_saas import iso  # noqa: E402

VARIANTS = {
    "SyncPoint (all on)":            dict(),
    "exclusive cursor + deep offsets": dict(cursor_mode="exclusive", offset_paging="deep"),
    "offset saved after the data":   dict(atomic=False),
    "restart object on 429":         dict(on_rate_limit="restart"),
    "no refresh window":             dict(refresh_window=0),
}

QUOTA = 25          # requests per rate-limit window (one window per scheduled job)
SCHEDULED_JOBS = 12
MAX_DRAIN_JOBS = 40


def seed_source(app: FakeHelpdesk, rng: random.Random):
    for _ in range(300):
        app.add_ticket(priority=rng.choice(["low", "normal", "high"]))
        if rng.random() < 0.35:
            app.tick()
    for _ in range(150):
        app.add_contact()
        if rng.random() < 0.35:
            app.tick()
    for _ in range(400):                      # history: the event log is the big object
        app.update_ticket(rng.randrange(1, app.next_ticket), status=rng.choice(
            ["open", "pending", "solved"]))
        if rng.random() < 0.35:
            app.tick()
    app.tick(60)


def mutate(app: FakeHelpdesk, rng: random.Random, backdated: list):
    r = rng.random()
    if r < 0.35:
        app.add_ticket(priority=rng.choice(["low", "normal", "high"]))
    elif r < 0.70:
        tid = rng.randrange(1, app.next_ticket)
        if rng.random() < 0.06:
            back = rng.randint(60, 1800)
            app.update_ticket(tid, status="closed", backdate=back)
            backdated.append(tid)
        else:
            app.update_ticket(tid, status=rng.choice(["open", "pending", "solved"]))
    elif r < 0.85:
        app.update_contact(rng.randrange(1, app.next_contact), name=f"n{rng.random():.4f}")
    else:
        app.add_contact()
    if rng.random() < 0.3:
        app.tick()


def compare(app: FakeHelpdesk, dest: SQLiteDestination) -> dict:
    out = {}
    for table, src in (("tickets", app.tickets), ("contacts", app.contacts)):
        got = {r["id"]: r for r in dest.rows(table)}
        missing = stale = 0
        for key, row in src.items():
            expect = dict(row, updated_at=iso(row["updated_at"]))
            if key not in got:
                missing += 1
            elif any(got[key].get(k) != v for k, v in expect.items()):
                stale += 1
        out[table] = {"missing": missing, "stale": stale, "rows": len(src)}
    src_events = Counter((e["ticket_id"], e["kind"], iso(e["at"])) for e in app.events)
    got_events = Counter((e["ticket_id"], e["kind"], e["at"]) for e in dest.rows("ticket_events"))
    out["ticket_events"] = {"missing": sum((src_events - got_events).values()),
                            "duplicated": sum((got_events - src_events).values()),
                            "rows": len(app.events)}
    return out


def run_trial(seed: int, variant: dict) -> dict:
    rng = random.Random(seed)
    app = FakeHelpdesk(quota=QUOTA, flaky_503=0.03, seed=seed)
    seed_source(app, rng)
    v = dict(variant)
    atomic = v.pop("atomic", True)
    on_rl = v.pop("on_rate_limit", "defer")
    opts = dict(refresh_window=3600)
    opts.update(v)
    client = SaaSClient("inproc", app.user, app.api_key, sleep=lambda s: None,
                        transport=in_process(app))
    dest = SQLiteDestination(atomic=atomic)
    pipe = Pipeline(client, dest, options=ReadOptions(**opts), on_rate_limit=on_rl,
                    wait_for_window=app.new_window)

    crash_rng = random.Random(seed * 7 + 1)
    backdated: list[int] = []
    mut_rng = random.Random(seed * 13 + 5)

    def maybe_crash(obj):
        if crash_rng.random() < 0.02:
            raise SimulatedCrash()

    def during_sync(a):
        if mut_rng.random() < 0.15:
            mutate(a, mut_rng, backdated)

    crashes = 0
    dest.crash_hook = maybe_crash
    app.on_request = during_sync
    for job in range(SCHEDULED_JOBS):
        if job == SCHEDULED_JOBS // 2:
            app.add_ticket_field("sla_breached", 0)
        try:
            pipe.run_job()
        except SimulatedCrash:
            crashes += 1
        app.new_window()
        app.tick(300)
        for _ in range(rng.randint(5, 25)):
            mutate(app, rng, backdated)

    # the source goes quiet; keep running scheduled jobs until everything is caught up
    dest.crash_hook = None
    app.on_request = None
    app.tick(60)
    drain_jobs, caught_up = 0, False
    while drain_jobs < MAX_DRAIN_JOBS:
        summary = pipe.run_job()
        drain_jobs += 1
        app.new_window()
        app.tick(300)
        if summary["kind"] == "incremental" and not summary["rate_limited"]:
            caught_up = True
            break
    result = compare(app, dest)
    result.update(requests=client.requests, crashes=crashes, drain_jobs=drain_jobs,
                  caught_up=caught_up, backdated=len(set(backdated)),
                  events_rows=len(app.events), rate_limited=app.stats["rate_limited"],
                  server_errors=app.stats["503"])
    return result


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--trials", type=int, default=100)
    ap.add_argument("--json", default=os.path.join(os.path.dirname(__file__), "results.json"))
    args = ap.parse_args()
    table = {}
    for name, variant in VARIANTS.items():
        agg = Counter()
        bad_trials = 0
        for t in range(args.trials):
            r = run_trial(t, variant)
            lost = (r["tickets"]["missing"] + r["contacts"]["missing"]
                    + r["ticket_events"]["missing"])
            stale = r["tickets"]["stale"] + r["contacts"]["stale"]
            dup = r["ticket_events"]["duplicated"]
            agg["lost"] += lost
            agg["stale"] += stale
            agg["duplicated"] += dup
            agg["requests"] += r["requests"]
            agg["crashes"] += r["crashes"]
            agg["not_caught_up"] += 0 if r["caught_up"] else 1
            agg["drain_jobs"] += r["drain_jobs"]
            agg["backdated"] += r["backdated"]
            agg["rate_limited"] += r["rate_limited"]
            agg["server_errors"] += r["server_errors"]
            agg["rows"] += (r["tickets"]["rows"] + r["contacts"]["rows"]
                            + r["ticket_events"]["rows"])
            if lost or stale or dup or not r["caught_up"]:
                bad_trials += 1
        agg["bad_trials"] = bad_trials
        table[name] = dict(agg)
        print(f"{name:34s} lost={agg['lost']:5d} stale={agg['stale']:5d} "
              f"dup={agg['duplicated']:5d} not_caught_up={agg['not_caught_up']:3d} "
              f"bad_trials={bad_trials:3d}/{args.trials} requests={agg['requests']} "
              f"crashes={agg['crashes']} 429s={agg['rate_limited']} 503s={agg['server_errors']} "
              f"backdated={agg['backdated']} rows={agg['rows']}", flush=True)
    with open(args.json, "w") as f:
        json.dump({"trials": args.trials, "quota_per_window": QUOTA, "variants": table}, f,
                  indent=1)


if __name__ == "__main__":
    main()
