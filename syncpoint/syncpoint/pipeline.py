"""Runs sync jobs, following the job rules in Hevo Edge's docs on rate limits:

* Each page is loaded together with its offset, so progress is never lost.
* On a rate-limit exception (HTTP 429) the job keeps what it already loaded, marks the
  object Deferred, and stops. The next scheduled job resumes from the saved offset.
* A historical job keeps running on later schedules until no object is Deferred;
  after that the object switches to incremental jobs.
* A resync job retries a rate-limited object up to five times, waiting for the next
  rate-limit window each time, before leaving it Deferred.
* Data refresh (re-reading a past window to catch backdated edits) runs after every
  object's incremental pass, with whatever quota is left, and keeps its own offset.
  It can never starve new data.

``on_rate_limit="restart"`` is the simpler alternative (throw away the partial work and
start the object again next time), kept only so the evaluation can compare the two.
"""
from __future__ import annotations

from .client import RateLimited
from .destination import SQLiteDestination
from .objects import HELPDESK_OBJECTS, ReadOptions, SourceObject, read_pages, read_refresh


class Pipeline:
    def __init__(self, client, dest: SQLiteDestination, objects: list[SourceObject] = None,
                 options: ReadOptions = None, on_rate_limit: str = "defer",
                 resync_retries: int = 5, wait_for_window=None):
        self.client = client
        self.dest = dest
        self.objects = objects or HELPDESK_OBJECTS
        self.options = options or ReadOptions()
        self.on_rate_limit = on_rate_limit
        self.resync_retries = resync_retries
        self.wait_for_window = wait_for_window or (lambda: None)

    # ------------------------------------------------------------------ jobs
    def run_job(self) -> dict:
        """One scheduled run over every object."""
        phases = [self.dest.state(o.name)[2] or "historical" for o in self.objects]
        kind = "historical" if "historical" in phases else "incremental"
        summary = {"kind": kind, "objects": {}, "rate_limited": False}
        start_requests = self.client.requests
        for obj in self.objects:
            if summary["rate_limited"]:
                # the quota belongs to the account, so the remaining objects wait too
                _, _, phase = self.dest.state(obj.name)
                self.dest.set_status(obj.name, "Deferred", phase or "historical")
                summary["objects"][obj.name] = {"status": "Deferred", "rows": 0}
                continue
            result = self._sync_object(obj)
            summary["objects"][obj.name] = result
            if result["status"] == "Deferred":
                summary["rate_limited"] = True
        if self.options.refresh_window and not summary["rate_limited"]:
            summary["refresh"] = {}
            for obj in self.objects:
                if obj.refreshable and self.dest.state(obj.name)[2] == "incremental":
                    r = self._refresh_object(obj)
                    summary["refresh"][obj.name] = r
                    if r["status"] == "Deferred":
                        summary["rate_limited"] = True
                        break
        summary["requests"] = self.client.requests - start_requests
        self.dest.log_job(kind, summary)
        return summary

    def resync(self, names: list[str]) -> dict:
        """Re-ingest objects from scratch, retrying through rate limits."""
        summary = {"kind": "resync", "objects": {}}
        for obj in [o for o in self.objects if o.name in names]:
            self.dest.reset(obj.name)
            for attempt in range(self.resync_retries + 1):
                result = self._sync_object(obj)
                if result["status"] != "Deferred":
                    break
                if attempt < self.resync_retries:
                    self.wait_for_window()
            result["attempts"] = attempt + 1
            summary["objects"][obj.name] = result
        self.dest.log_job("resync", summary)
        return summary

    # ------------------------------------------------------------------ refresh
    def _refresh_object(self, obj: SourceObject) -> dict:
        key = obj.name + "#refresh"
        saved, status, _ = self.dest.state(key)
        if saved and status == "Deferred":           # finish the pass that was interrupted
            since, until = saved["ts"], saved["until"]
        else:                                       # start a new pass behind the offset
            until = self.dest.state(obj.name)[0]["ts"]
            since = max(0, until - self.options.refresh_window)
        rows_loaded = 0
        try:
            for rows, off, _ in read_refresh(self.client, obj, since, until, self.options):
                self.dest.commit_page(obj.name, rows, obj.primary_key, off, "In progress",
                                      "refresh", state_key=key)
                rows_loaded += len(rows)
        except RateLimited:
            self.dest.set_status(key, "Deferred", "refresh")
            return {"status": "Deferred", "rows": rows_loaded}
        self.dest.set_status(key, "Completed", "refresh")
        return {"status": "Completed", "rows": rows_loaded}

    # ------------------------------------------------------------------ one object
    def _sync_object(self, obj: SourceObject) -> dict:
        offset, _, phase = self.dest.state(obj.name)
        phase = phase or "historical"
        opt = self.options
        rows_loaded, pages = 0, 0
        if self.on_rate_limit == "restart":
            buffered, last = [], offset
            try:
                for rows, new_offset in read_pages(self.client, obj, offset, opt):
                    buffered.extend(rows)
                    last = new_offset
                    pages += 1
            except RateLimited:
                self.dest.set_status(obj.name, "Deferred", phase)
                return {"status": "Deferred", "rows": 0, "pages": pages}
            self.dest.commit_page(obj.name, buffered, obj.primary_key, last, "Completed",
                                  "incremental")
            return {"status": "Completed", "rows": len(buffered), "pages": pages}

        try:
            for rows, new_offset in read_pages(self.client, obj, offset, opt):
                self.dest.commit_page(obj.name, rows, obj.primary_key, new_offset,
                                      "In progress", phase)
                rows_loaded += len(rows)
                pages += 1
        except RateLimited:
            self.dest.set_status(obj.name, "Deferred", phase)
            return {"status": "Deferred", "rows": rows_loaded, "pages": pages}
        self.dest.set_status(obj.name, "Completed", "incremental")
        return {"status": "Completed", "rows": rows_loaded, "pages": pages}
