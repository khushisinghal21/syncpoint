# SyncPoint

SyncPoint is a small SaaS source connector in Python. It copies three objects from a helpdesk-style REST API into SQLite. It is built to answer one question: after rate limits, crashes and a source that keeps changing during the sync, does the destination still match the source row for row?

Its job rules follow Hevo Edge's documentation on [rate limit exceptions](https://docs.hevodata.com/edge/data-ingestion/rate-limit-exceptions/handling-rate-limit-exceptions/) and [historical, incremental and refresh syncs](https://docs.hevodata.com/edge/data-ingestion/types-of-data-synchronization/). The source is a local fake API, so everything runs offline with the Python standard library (pytest for the tests). Python 3.10 or newer.

## What it does

| Connector concern | How SyncPoint handles it |
| --- | --- |
| Auth | HTTP Basic Auth on every request; a 401 stops the job with a clear error. |
| Pagination | Three styles: an opaque next-page cursor (tickets), `offset` and `limit` (contacts), and position in an append-only log (ticket events). |
| Historical, then incremental | The first run reads everything. After that, each object resumes from its saved offset. |
| Progress | Each page is written in the same SQLite transaction as the object's new offset, so data and offset are always saved together. |
| HTTP 429 | The job keeps what it already loaded, saves the offset, marks the object Deferred and stops. The next scheduled run resumes from that offset. A resync retries up to five times, one rate-limit window apart. |
| HTTP 5xx | Retried with exponential backoff, up to three times. |
| Load modes | Merge (upsert) on the primary key, or Append when an object has none. |
| Schema changes | A new field in the source becomes a new column (`ALTER TABLE ... ADD COLUMN`) without stopping the job. |
| Backdated edits | A refresh pass re-reads the last hour behind the offset. It runs only after every object's incremental pass, with whatever quota is left, and keeps its own offset. |

## Results

`eval/run_eval.py` runs 100 randomised trials. In each one, a helpdesk with about 1,400 rows is synced over 12 scheduled jobs while the source keeps changing:

- writes land during the sync, several per clock second, so `updated_at` values tie;
- the account allows 25 requests per rate-limit window, so the event log (about 840 rows, 42 pages) cannot be read in one window;
- about 2% of page commits crash, before or after the data is saved;
- about 3% of requests fail with 503;
- some edits are stamped up to 30 minutes in the past;
- tickets gain a new field halfway through.

Then the source goes quiet and jobs run until every object is caught up. Every source row is compared with the destination. Each variant turns off one idea, so its effect shows on its own.

| Variant | Rows missing | Rows stale | Rows duplicated | Trials wrong | Requests |
| --- | ---: | ---: | ---: | ---: | ---: |
| SyncPoint, all on | 0 | 0 | 0 | 0 of 100 | 22,853 |
| Exclusive timestamp cursor and deep offsets | 153 | 97 | 0 | 91 of 100 | 22,782 |
| Offset saved after the data, not with it | 0 | 0 | 1,289 | 60 of 100 | 22,853 |
| Restart the object on every 429 | 85,764 | 387 | 0 | 100 of 100 (never caught up) | 133,967 |
| No refresh window | 9 | 317 | 0 | 95 of 100 | 10,101 |

Across the 100 SyncPoint trials there were 140,591 source rows, 405 simulated crashes, 239 rate-limit responses, 684 server errors and 469 backdated edits. The destination matched the source exactly in every trial.

## What the evaluation caught

1. **An exclusive timestamp cursor loses data.** Resuming from `updated_at + 1s` skips anything written later in that same second, and anything in that second still unread when a 429 stopped the job. SyncPoint resumes from the same second, inclusive, and lets the primary-key merge drop the repeats.
2. **Deep `offset` paging skips rows that move.** If a row is updated while the listing is being read, it jumps to the end and every later row shifts back by one. The next `offset=` page then misses a row, and the saved offset has already passed it. SyncPoint starts every page again from the highest `updated_at` read so far.
3. **Saving the offset after the data duplicates rows.** A crash between the two writes means the next run re-reads pages that were already loaded. With a primary key that is harmless, but the append-only event log ended up with 1,289 duplicate rows.
4. **Restarting on a 429 never finishes a big object.** When an object needs more requests than one rate-limit window allows, starting it again from the beginning each run can never complete it. Saving the offset and deferring finishes it over a few windows.
5. **The refresh window costs requests.** It caught all 469 backdated edits, but runs with it made about 2.3 times as many requests (22,853 against 10,101). That is why it runs last and keeps its own offset.

## Run it

```bash
python -m pytest -q                      # 14 tests over real HTTP against the fake API
python demo.py                           # one sync, job by job
python eval/run_eval.py --trials 100     # the table above (about 45 seconds)
```

`demo.py` output:

```
job 1      historical   13 req | tickets Completed +200, contacts Deferred +38, ticket_events Deferred +0
           hit HTTP 429; saved offsets: tickets={'ts': 1797000123}, contacts={'ts': 1797000078}, ticket_events=None
job 2      historical   13 req | tickets Completed +2, contacts Completed +24, ticket_events Deferred +180
           hit HTTP 429; saved offsets: tickets={'ts': 1797000123}, contacts={'ts': 1797000085}, ticket_events={'pos': 180}
job 3      historical   13 req | tickets Completed +2, contacts Completed +3, ticket_events Completed +170 | refresh: tickets Deferred +20
...
job 6      incremental  13 req | tickets Completed +5, contacts Completed +3, ticket_events Completed +3 | refresh: tickets Deferred +180
           new column: [('tickets', 'sla_breached')], ticket 7 sla_breached=1, ticket 9 status=closed
           rows: tickets 201/201, contacts 60/60, events 353/353; API answered 5 requests with 429
```

## Layout

```
syncpoint/fake_saas.py    the helpdesk API: Basic Auth, quota and 429s, 503s, coarse clock, live writes
syncpoint/client.py       HTTP client: Basic Auth header, 429 -> RateLimited, 5xx retries with backoff
syncpoint/objects.py      the three source objects and their page readers; the refresh reader
syncpoint/destination.py  SQLite tables, schema changes, merge/append, offsets saved with each page
syncpoint/pipeline.py     historical, incremental, resync and refresh jobs; Deferred handling
tests/                    14 tests, one per behaviour above
eval/run_eval.py          the randomised comparison
```

## Limits and next steps

- If a single second holds more rows than the quota can read in one window, resuming inclusive of that second cannot make progress. A real connector would need the API's own cursor or an id tiebreak for that case.
- The refresh window is fixed at one hour. Hevo's docs size it per source (for example, 30 days for HubSpot daily analytics). I'd like to learn how that choice is made.
- Historical and incremental jobs run one after the other here. Hevo Edge runs them in parallel and stages incremental loads until the historical job finishes.
- Not handled yet: deleted records, OAuth token refresh, and a field changing type.
- SQLite stands in for a warehouse destination.
