"""SQLite event store: every change to a job, node, partition or reservation.

Two tables do the work. ``versions`` keeps the full record each time an entity
changes, so the state at any past moment is the newest version at or before
that moment. ``events`` keeps the field-level differences, which is what the
explainer and the trust score read.
"""
from __future__ import annotations

import json
import os
import sqlite3
import time

from .collect import KINDS

SCHEMA = """
CREATE TABLE IF NOT EXISTS versions (
  ts REAL NOT NULL, kind TEXT NOT NULL, id TEXT NOT NULL,
  deleted INTEGER NOT NULL DEFAULT 0, body TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS versions_lookup ON versions(kind, id, ts);
CREATE INDEX IF NOT EXISTS versions_ts ON versions(ts);
CREATE TABLE IF NOT EXISTS events (
  ts REAL NOT NULL, kind TEXT NOT NULL, id TEXT NOT NULL,
  field TEXT NOT NULL, old TEXT, new TEXT
);
CREATE INDEX IF NOT EXISTS events_lookup ON events(kind, id, ts);
CREATE INDEX IF NOT EXISTS events_ts ON events(ts);
CREATE TABLE IF NOT EXISTS samples (ts REAL PRIMARY KEY, jobs INTEGER, nodes INTEGER, changes INTEGER);
CREATE TABLE IF NOT EXISTS kv (k TEXT PRIMARY KEY, v TEXT);
"""

# Fields that change on every poll and carry no decision; kept out of the event log.
FOREVER = 1e18  # "latest": no upper bound, so clock skew cannot hide rows
NOISY = {"jobs": set(), "nodes": set(), "partitions": set(), "reservations": set(), "licenses": set()}


def default_path() -> str:
    return os.environ.get("WWSLURM_DB", "/var/lib/wwslurm/events.db")


class Store:
    def __init__(self, path: str | None = None):
        self.path = path or default_path()
        if self.path != ":memory:":
            d = os.path.dirname(os.path.abspath(self.path))
            os.makedirs(d, exist_ok=True)
        self.db = sqlite3.connect(self.path, timeout=30)
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.execute("PRAGMA synchronous=NORMAL")
        self.db.executescript(SCHEMA)
        self._last: dict | None = None

    def close(self) -> None:
        self.db.close()

    # -- writing -----------------------------------------------------------
    def record(self, state: dict) -> int:
        """Store the differences between ``state`` and the last recorded state."""
        ts = float(state["ts"])
        prev = self._last if self._last is not None else self.state_at(ts, live_only=False)
        changes = 0
        cur = self.db.cursor()
        for kind in KINDS:
            new_items = state.get(kind, {})
            old_items = prev.get(kind, {})
            for eid, rec in new_items.items():
                old = old_items.get(eid)
                if old == rec:
                    continue
                cur.execute(
                    "INSERT INTO versions(ts, kind, id, deleted, body) VALUES (?,?,?,0,?)",
                    (ts, kind, eid, json.dumps(rec, sort_keys=True)),
                )
                changes += 1
                if old is None:
                    cur.execute(
                        "INSERT INTO events VALUES (?,?,?,?,?,?)",
                        (ts, kind, eid, "_created", None, _summary(kind, rec)),
                    )
                    continue
                for field, val in rec.items():
                    if old.get(field) != val and field not in NOISY[kind]:
                        cur.execute(
                            "INSERT INTO events VALUES (?,?,?,?,?,?)",
                            (ts, kind, eid, field, _s(old.get(field)), _s(val)),
                        )
            for eid, old in old_items.items():
                if eid not in new_items:
                    cur.execute(
                        "INSERT INTO versions(ts, kind, id, deleted, body) VALUES (?,?,?,1,?)",
                        (ts, kind, eid, json.dumps(old, sort_keys=True)),
                    )
                    cur.execute(
                        "INSERT INTO events VALUES (?,?,?,?,?,?)",
                        (ts, kind, eid, "_gone", _summary(kind, old), None),
                    )
                    changes += 1
        cur.execute(
            "INSERT OR REPLACE INTO samples VALUES (?,?,?,?)",
            (ts, len(state.get("jobs", {})), len(state.get("nodes", {})), changes),
        )
        self.db.commit()
        self._last = state
        return changes

    # -- reading -----------------------------------------------------------
    def state_at(self, ts: float | None = None, live_only: bool = True) -> dict:
        """Rebuild cluster state as it was at ``ts`` (default: latest)."""
        ts = FOREVER if ts is None else ts
        state: dict = {"ts": ts}
        for kind in KINDS:
            rows = self.db.execute(
                """SELECT v.id, v.deleted, v.body FROM versions v
                   JOIN (SELECT id, MAX(ts) AS mts FROM versions
                         WHERE kind=? AND ts<=? GROUP BY id) m
                   ON v.id=m.id AND v.ts=m.mts WHERE v.kind=?""",
                (kind, ts, kind),
            ).fetchall()
            state[kind] = {r[0]: json.loads(r[2]) for r in rows if not r[1]}
        sample = self.db.execute("SELECT MAX(ts) FROM samples WHERE ts<=?", (ts,)).fetchone()
        state["sample_ts"] = sample[0] if sample else None
        return state

    def last_version(self, kind: str, eid: str, ts: float | None = None) -> dict | None:
        """Newest stored record for an entity, even after it has left the queue."""
        ts = FOREVER if ts is None else ts
        row = self.db.execute(
            "SELECT body FROM versions WHERE kind=? AND id=? AND ts<=? ORDER BY ts DESC LIMIT 1",
            (kind, str(eid), ts),
        ).fetchone()
        return json.loads(row[0]) if row else None

    def history(self, kind: str, eid: str, since: float = 0, until: float | None = None) -> list[tuple]:
        until = FOREVER if until is None else until
        return self.db.execute(
            "SELECT ts, field, old, new FROM events WHERE kind=? AND id=? AND ts>=? AND ts<=? ORDER BY ts",
            (kind, str(eid), since, until),
        ).fetchall()

    def events(self, since: float = 0, until: float | None = None, kind: str | None = None,
               field: str | None = None) -> list[tuple]:
        until = FOREVER if until is None else until
        q = "SELECT ts, kind, id, field, old, new FROM events WHERE ts>=? AND ts<=?"
        args: list = [since, until]
        if kind:
            q += " AND kind=?"
            args.append(kind)
        if field:
            q += " AND field=?"
            args.append(field)
        return self.db.execute(q + " ORDER BY ts", args).fetchall()

    def span(self) -> tuple[float | None, float | None, int]:
        row = self.db.execute("SELECT MIN(ts), MAX(ts), COUNT(*) FROM samples").fetchone()
        return row[0], row[1], row[2]

    def prune(self, before: float) -> int:
        """Drop history older than ``before`` while keeping one baseline version per entity."""
        cur = self.db.cursor()
        cur.execute(
            """DELETE FROM versions WHERE ts<? AND rowid NOT IN (
                 SELECT v.rowid FROM versions v JOIN (
                   SELECT kind, id, MAX(ts) AS mts FROM versions WHERE ts<? GROUP BY kind, id) m
                 ON v.kind=m.kind AND v.id=m.id AND v.ts=m.mts WHERE v.deleted=0)""",
            (before, before),
        )
        n = cur.rowcount
        cur.execute("DELETE FROM events WHERE ts<?", (before,))
        cur.execute("DELETE FROM samples WHERE ts<?", (before,))
        self.db.commit()
        self._last = None
        return n


def _s(v) -> str | None:
    if v is None:
        return None
    if isinstance(v, (dict, list)):
        return json.dumps(v, sort_keys=True)
    return str(v)


def _summary(kind: str, rec: dict) -> str:
    if kind == "jobs":
        return f"{rec.get('state')} user={rec.get('user')} partition={rec.get('partition')}"
    if kind == "nodes":
        return f"{rec.get('state')}"
    return ""
