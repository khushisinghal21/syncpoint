"""SQLite destination: tables that follow the source schema, plus the sync state.

Each page of rows is written in the same transaction as the object's new offset and
status. Either both land or neither does, so a crash between "loaded the data" and
"saved the offset" cannot happen. (Set ``atomic=False`` to see what goes wrong when
the offset is saved separately.)
"""
from __future__ import annotations

import json
import sqlite3


class SimulatedCrash(Exception):
    """Stands in for the process dying (OOM kill, deploy, node loss)."""


def _sql_type(v) -> str:
    if isinstance(v, bool) or isinstance(v, int):
        return "INTEGER"
    if isinstance(v, float):
        return "REAL"
    return "TEXT"


def _q(name: str) -> str:
    return '"' + name.replace('"', '""') + '"'


class SQLiteDestination:
    def __init__(self, path: str = ":memory:", atomic: bool = True):
        self.db = sqlite3.connect(path, isolation_level=None)
        self.atomic = atomic
        self.crash_hook = None          # callable(object_name) that may raise SimulatedCrash
        self.db.execute("CREATE TABLE IF NOT EXISTS _sync_state (object TEXT PRIMARY KEY,"
                        " offset TEXT, status TEXT, job TEXT)")
        self.db.execute("CREATE TABLE IF NOT EXISTS _sync_jobs (id INTEGER PRIMARY KEY,"
                        " kind TEXT, summary TEXT)")
        self.columns_added: list[tuple[str, str]] = []

    # ------------------------------------------------------------------ state
    def state(self, obj: str):
        row = self.db.execute("SELECT offset, status, job FROM _sync_state WHERE object=?",
                              (obj,)).fetchone()
        if not row:
            return None, None, None
        return (json.loads(row[0]) if row[0] else None), row[1], row[2]

    def set_status(self, obj: str, status: str, job: str):
        offset, _, _ = self.state(obj)
        self._write_state(obj, offset, status, job)

    def _write_state(self, obj, offset, status, job):
        self.db.execute("INSERT INTO _sync_state VALUES (?,?,?,?) ON CONFLICT(object) DO UPDATE"
                        " SET offset=excluded.offset, status=excluded.status, job=excluded.job",
                        (obj, json.dumps(offset) if offset is not None else None, status, job))

    def reset(self, obj: str):
        self.db.execute("DELETE FROM _sync_state WHERE object=?", (obj,))

    def log_job(self, kind: str, summary: dict):
        self.db.execute("INSERT INTO _sync_jobs (kind, summary) VALUES (?,?)",
                        (kind, json.dumps(summary)))

    # ------------------------------------------------------------------ data
    def commit_page(self, obj: str, rows: list[dict], primary_key, offset, status: str, job: str,
                    state_key: str = None):
        state_key = state_key or obj
        if self.atomic:
            self.db.execute("BEGIN IMMEDIATE")
            try:
                self._load(obj, rows, primary_key)
                self._write_state(state_key, offset, status, job)
                if self.crash_hook:
                    self.crash_hook(obj)          # dies before COMMIT: nothing is kept
                self.db.execute("COMMIT")
            except BaseException:
                self.db.execute("ROLLBACK")
                raise
        else:
            self.db.execute("BEGIN IMMEDIATE")
            self._load(obj, rows, primary_key)
            self.db.execute("COMMIT")
            if self.crash_hook:
                self.crash_hook(obj)              # dies after the data, before the offset
            self._write_state(state_key, offset, status, job)

    def _load(self, table: str, rows: list[dict], pk):
        if not rows:
            return
        self._ensure_columns(table, rows, pk)
        cols = sorted({c for r in rows for c in r})
        names = ",".join(_q(c) for c in cols)
        marks = ",".join("?" for _ in cols)
        sql = f"INSERT INTO {_q(table)} ({names}) VALUES ({marks})"
        if pk:
            updates = ",".join(f"{_q(c)}=excluded.{_q(c)}" for c in cols if c != pk)
            sql += f" ON CONFLICT({_q(pk)}) DO UPDATE SET {updates}"
        self.db.executemany(sql, [tuple(r.get(c) for c in cols) for r in rows])

    def _ensure_columns(self, table, rows, pk):
        existing = self.table_columns(table)
        sample = {}
        for r in rows:
            for k, v in r.items():
                if v is not None:
                    sample.setdefault(k, v)
                else:
                    sample.setdefault(k, None)
        if not existing:
            defs = []
            for c, v in sorted(sample.items()):
                d = f"{_q(c)} {_sql_type(v)}"
                if c == pk:
                    d += " PRIMARY KEY"
                defs.append(d)
            self.db.execute(f"CREATE TABLE {_q(table)} ({', '.join(defs)})")
            return
        for c, v in sorted(sample.items()):
            if c not in existing:      # the source added a field: add the column, keep going
                self.db.execute(f"ALTER TABLE {_q(table)} ADD COLUMN {_q(c)} {_sql_type(v)}")
                self.columns_added.append((table, c))

    def table_columns(self, table: str) -> list[str]:
        return [r[1] for r in self.db.execute(f"PRAGMA table_info({_q(table)})")]

    def rows(self, table: str) -> list[dict]:
        cols = self.table_columns(table)
        if not cols:
            return []
        cur = self.db.execute(f"SELECT {','.join(_q(c) for c in cols)} FROM {_q(table)}")
        return [dict(zip(cols, r)) for r in cur]
