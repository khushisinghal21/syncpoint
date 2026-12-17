"""Source objects and how each one is read page by page.

Every reader is a generator that yields ``(rows, offset_after_this_page)``. The pipeline
commits each page together with its offset, so a run that stops for any reason
(rate limit, crash, deploy) resumes from the last committed page.

Offsets are small JSON dicts so they can be stored next to the data.
"""
from __future__ import annotations

from dataclasses import dataclass, field

from .fake_saas import iso, parse_iso


@dataclass
class ReadOptions:
    # "lookback": resume from the last updated_at *inclusive* and re-read that second,
    #             relying on primary-key merge to drop the repeats (safe).
    # "exclusive": resume from last updated_at + 1 second (a common shortcut; loses
    #             records written later in that same second).
    cursor_mode: str = "lookback"
    # "reanchor": for offset/limit APIs, restart every page from the last updated_at
    #             instead of jumping to a deeper offset (safe when rows move).
    # "deep":     keep increasing ?offset= across the listing (rows that move while
    #             we read shift the pages and some rows are never returned).
    offset_paging: str = "reanchor"
    refresh_window: int = 0       # seconds to re-read behind the offset (catches backdated edits)
    page_size: int = 20


@dataclass
class SourceObject:
    name: str
    primary_key: str | None       # None means Append load mode
    reader: str                   # "keyset", "offset" or "position"
    path: str
    list_key: str
    refreshable: bool = False
    meta: dict = field(default_factory=dict)

    @property
    def load_mode(self) -> str:
        return "merge" if self.primary_key else "append"


HELPDESK_OBJECTS = [
    SourceObject("tickets", "id", "keyset", "/api/v2/tickets", "tickets", refreshable=True),
    SourceObject("contacts", "id", "offset", "/api/v2/contacts", "contacts"),
    SourceObject("ticket_events", None, "position", "/api/v2/ticket_events", "events"),
]


def read_pages(client, obj: SourceObject, offset: dict | None, opt: ReadOptions):
    if obj.reader == "keyset":
        yield from _read_keyset(client, obj, offset, opt)
    elif obj.reader == "offset":
        yield from _read_offset(client, obj, offset, opt)
    elif obj.reader == "position":
        yield from _read_position(client, obj, offset, opt)
    else:
        raise ValueError(obj.reader)


def _start(offset, opt, refreshable=False):
    if not offset:
        return 0
    if opt.cursor_mode == "exclusive":
        return offset["ts"] + 1
    return offset["ts"]


def read_refresh(client, obj: SourceObject, since: int, until: int, opt: ReadOptions):
    """Re-read rows updated between ``since`` and ``until`` (a past window that the
    incremental offset has already passed). Rows are merged on the primary key, so
    re-reading is harmless; anything newer than ``until`` is left to incremental."""
    cursor, hi = None, since
    while True:
        body = client.get(obj.path, {"updated_since": iso(since), "limit": opt.page_size,
                                     "cursor": cursor})
        rows = [r for r in body[obj.list_key] if parse_iso(r["updated_at"]) <= until]
        for r in rows:
            hi = max(hi, parse_iso(r["updated_at"]))
        done = not body.get("next_cursor") or len(rows) < len(body[obj.list_key])
        yield rows, {"ts": hi, "until": until}, done
        if done:
            return
        cursor = body["next_cursor"]


def _read_keyset(client, obj, offset, opt):
    """API pages with an opaque next_cursor inside one listing (``updated_since`` fixed)."""
    hi = offset["ts"] if offset else 0
    since = _start(offset, opt)
    cursor = None
    while True:
        body = client.get(obj.path, {"updated_since": iso(since), "limit": opt.page_size,
                                     "cursor": cursor})
        rows = body[obj.list_key]
        for r in rows:
            hi = max(hi, parse_iso(r["updated_at"]))
        yield rows, {"ts": hi}
        cursor = body.get("next_cursor")
        if not cursor:
            return


def _read_offset(client, obj, offset, opt):
    """API pages with ?offset=&limit= over a list sorted by (updated_at, id)."""
    hi = offset["ts"] if offset else 0
    if opt.offset_paging == "deep":
        since, pos = _start(offset, opt), 0
        while True:
            body = client.get(obj.path, {"updated_since": iso(since), "offset": pos,
                                         "limit": opt.page_size})
            rows = body[obj.list_key]
            for r in rows:
                hi = max(hi, parse_iso(r["updated_at"]))
            yield rows, {"ts": hi}
            if not body.get("has_more"):
                return
            pos += opt.page_size
    # re-anchor: every request starts again at the highest updated_at read so far
    since = _start(offset, opt)
    seen, skip = set(), 0
    while True:
        body = client.get(obj.path, {"updated_since": iso(since), "offset": skip,
                                     "limit": opt.page_size})
        rows = body[obj.list_key]
        fresh = []
        for r in rows:
            key = (r["updated_at"], r[obj.primary_key])
            if key not in seen:
                seen.add(key)
                fresh.append(r)
                hi = max(hi, parse_iso(r["updated_at"]))
        yield fresh, {"ts": hi}
        if not body.get("has_more"):
            return
        if fresh:
            since, skip = hi, 0
        else:                       # one second holds more rows than a page: step inside it
            skip += opt.page_size


def _read_position(client, obj, offset, opt):
    """Append-only log paged by position. No primary key, so every row is new."""
    pos = offset["pos"] if offset else 0
    while True:
        body = client.get(obj.path, {"position": pos, "limit": opt.page_size})
        rows = body[obj.list_key]
        pos = body["next_position"]
        yield rows, {"pos": pos}
        if len(rows) < opt.page_size:
            return
