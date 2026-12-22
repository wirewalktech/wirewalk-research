"""Shadow scheduler: plan the queue forward from a recorded or live state.

The planner places pending jobs in priority order on a per-node timeline, the
same way Slurm's backfill scheduler builds its plan: every job is assumed to
run to its time limit, a job starts at the earliest moment enough nodes can
hold it for its whole limit, and a lower-priority job may start earlier only
if it does not push back anything planned ahead of it.

It models nodes, CPUs, memory, GPUs, partitions, features, required and
excluded nodes, reservations, licenses, dependencies, begin times and holds.
It does not model association or QOS limits, fair-share decay during the
plan, preemption, or topology. Treat its start times the way you treat
``squeue --start``: a forecast that is good for comparing two scenarios.
"""
from __future__ import annotations

import copy
import math
import re
from dataclasses import dataclass, field

from .util import INFINITE

INF = float("inf")
# Slurm's backfill works on a time grid (bf_resolution, 60 s by default), so a
# gap that fits a job to the second is not used. Ask for the same margin.
SLACK = 60
UNUSABLE_STATES = {"DOWN", "FAIL", "FAILING", "FUTURE", "UNKNOWN", "ERROR"}
UNUSABLE_FLAGS = {"DRAIN", "DRAINING", "DRAINED", "NOT_RESPONDING", "FAIL", "MAINTENANCE", "INVALID_REG",
                  "REBOOT_REQUESTED", "REBOOT_ISSUED", "POWER_DOWN", "POWERING_DOWN"}
ACTIVE = {"RUNNING", "SUSPENDED", "COMPLETING", "CONFIGURING", "STAGE_OUT", "SIGNALING", "STOPPED"}
PENDING = {"PENDING"}


@dataclass
class Alloc:
    start: float
    end: float
    cpus: float
    mem: float
    gpus: float
    who: str  # "job:123", "resv:maint", "state:DRAIN", "scenario:drain"
    whole: bool = False


@dataclass
class NodeLine:
    name: str
    cpus: float
    mem: float
    gpus: float
    weight: int
    features: set
    partitions: set
    allocs: list = field(default_factory=list)

    def usage_at(self, t: float, skip: str | None = None):
        c = m = g = 0.0
        whole = False
        for a in self.allocs:
            if a.start <= t < a.end and a.who != skip:
                c += a.cpus
                m += a.mem
                g += a.gpus
                whole = whole or a.whole
        return c, m, g, whole

    def fits(self, t: float, dur: float, d: "Demand", skip: str | None = None) -> bool:
        end = t + dur + SLACK
        points = [t] + [a.start for a in self.allocs if t < a.start < end]
        for p in points:
            c, m, g, whole = self.usage_at(p, skip)
            if whole:
                return False
            if d.whole and (c or g or m):
                return False
            if c + d.cpus > self.cpus + 1e-9 or g + d.gpus > self.gpus + 1e-9:
                return False
            if self.mem and m + d.mem > self.mem + 1e-9:
                return False
        return True

    def next_fit(self, t: float, dur: float, d: "Demand", skip: str | None = None) -> float:
        if d.cpus > self.cpus or d.gpus > self.gpus or (self.mem and d.mem > self.mem):
            return INF
        for p in [t] + sorted({a.end for a in self.allocs if a.end > t and a.end < INF}):
            if self.fits(p, dur, d, skip):
                return p
        return INF

    def blockers(self, t: float, dur: float) -> list[Alloc]:
        end = t + dur
        return [a for a in self.allocs if a.start < end and a.end > t]


@dataclass
class Demand:
    cpus: float
    mem: float
    gpus: float
    whole: bool = False


@dataclass
class Placement:
    job_id: str
    start: float
    end: float
    nodes: list
    note: str = ""


class Pool:
    """A counted resource over time (a license)."""

    def __init__(self, total: float):
        self.total = total
        self.uses: list[tuple[float, float, float, str]] = []

    def used_at(self, t: float) -> float:
        return sum(n for s, e, n, _ in self.uses if s <= t < e)

    def fits(self, t: float, dur: float, n: float) -> bool:
        end = t + dur
        for p in [t] + [s for s, e, _, _ in self.uses if t < s < end]:
            if self.used_at(p) + n > self.total + 1e-9:
                return False
        return True

    def next_fit(self, t: float, dur: float, n: float) -> float:
        if n > self.total:
            return INF
        for p in [t] + sorted({e for s, e, _, _ in self.uses if e > t and e < INF}):
            if self.fits(p, dur, n):
                return p
        return INF


def node_usable(n: dict) -> bool:
    if n.get("state") in UNUSABLE_STATES:
        return False
    return not (set(n.get("state_flags", [])) & UNUSABLE_FLAGS)


def job_demand(job: dict) -> Demand:
    n = max(1, int(job.get("nodes") or 1))
    return Demand(
        cpus=math.ceil((job.get("cpus") or 1) / n),
        mem=(job.get("mem_mb") or 0) / n,
        gpus=math.ceil((job.get("gpus") or 0) / n),
        whole=bool(job.get("exclusive")),
    )


def features_ok(expr: str, have: set) -> bool:
    """Supports ``a&b``, ``a|b`` and counts like ``a*2`` (count ignored)."""
    expr = (expr or "").strip()
    if not expr:
        return True
    expr = re.sub(r"[\[\]()]", "", expr)
    for conj in expr.split("&"):
        opts = [re.sub(r"\*\d+$", "", o).strip() for o in conj.split("|")]
        if not any(o in have for o in opts if o):
            return False
    return True


def priority_key(job: dict, parts: dict):
    tiers = [parts.get(p, {}).get("priority_tier", 1) for p in (job.get("partition") or "").split(",")]
    return (-max(tiers or [1]), -(job.get("priority") or 0), job.get("submit") or 0, job.get("id") or 0)


class Plan:
    def __init__(self, state: dict):
        self.now = float(state["ts"])
        self.state = state
        self.nodes: dict[str, NodeLine] = {}
        self.pools: dict[str, Pool] = {}
        self.placed: dict[str, Placement] = {}
        self.unplanned: dict[str, str] = {}
        self.order: list[str] = []
        self._build()

    # -- construction ------------------------------------------------------
    def _build(self) -> None:
        st = self.state
        for name, n in st.get("nodes", {}).items():
            line = NodeLine(name, n.get("cpus", 0), n.get("mem_mb", 0), n.get("gpus", 0),
                            n.get("weight", 1), set(n.get("features", [])), set(n.get("partitions", [])))
            if not node_usable(n):
                flags = "+".join([n.get("state", "")] + n.get("state_flags", []))
                line.allocs.append(Alloc(-INF, INF, 0, 0, 0, f"state:{flags}", whole=True))
            self.nodes[name] = line
        for pname, p in st.get("partitions", {}).items():
            for nn in p.get("nodes", []):
                if nn in self.nodes:
                    self.nodes[nn].partitions.add(pname)
            if "DOWN" in p.get("state", "") or "INACTIVE" in p.get("state", ""):
                pass  # handled per job: a down partition starts nothing
        for name, lic in st.get("licenses", {}).items():
            self.pools[name] = Pool(lic.get("total", 0))
        for rname, r in st.get("reservations", {}).items():
            if r.get("end", 0) <= self.now:
                continue
            for nn in r.get("nodes", []):
                if nn in self.nodes:
                    self.nodes[nn].allocs.append(
                        Alloc(r.get("start", self.now), r.get("end", INF), 0, 0, 0, f"resv:{rname}", whole=True))
            for lname, cnt in (r.get("licenses") or {}).items():
                self.pools.setdefault(lname, Pool(cnt)).uses.append(
                    (r.get("start", self.now), r.get("end", INF), cnt, f"resv:{rname}"))
        for jid, j in st.get("jobs", {}).items():
            if j.get("state") not in ACTIVE:
                continue
            start = j.get("start") or self.now
            end = start + (j.get("time_limit") or INFINITE)
            if end <= self.now:
                end = self.now + 60  # over its limit and still here: about to be killed
            d = job_demand(j)
            for nn in j.get("node_list", []):
                if nn in self.nodes:
                    self.nodes[nn].allocs.append(Alloc(start, end, d.cpus, d.mem, d.gpus, f"job:{jid}", d.whole))
            for lname, cnt in (j.get("licenses") or {}).items():
                self.pools.setdefault(lname, Pool(cnt)).uses.append((start, end, cnt, f"job:{jid}"))
            self.placed[jid] = Placement(jid, start, end, list(j.get("node_list", [])), "running")

    # -- planning ----------------------------------------------------------
    def run(self, depth: int | None = None) -> "Plan":
        parts = self.state.get("partitions", {})
        pending = [j for j in self.state.get("jobs", {}).values() if j.get("state") in PENDING]
        pending.sort(key=lambda j: priority_key(j, parts))
        for i, job in enumerate(pending):
            jid = str(job["id"])
            if depth is not None and i >= depth:
                self.unplanned[jid] = "beyond planning depth"
                continue
            self.order.append(jid)
            self.place(job)
        return self

    def candidates(self, job: dict, partition: str) -> list[NodeLine]:
        d = job_demand(job)
        exc = set(job.get("exc_nodes", []))
        resv = job.get("reservation")
        resv_nodes = None
        if resv and resv in self.state.get("reservations", {}):
            resv_nodes = set(self.state["reservations"][resv].get("nodes", []))
        out = []
        for n in self.nodes.values():
            if partition and partition not in n.partitions:
                continue
            if n.name in exc:
                continue
            if resv_nodes is not None and resv_nodes and n.name not in resv_nodes:
                continue
            if not features_ok(job.get("features", ""), n.features):
                continue
            if d.cpus > n.cpus or d.gpus > n.gpus or (n.mem and d.mem > n.mem):
                continue
            out.append(n)
        return out

    def earliest_allowed(self, job: dict) -> tuple[float, str]:
        if job.get("hold") or (job.get("priority") == 0):
            return INF, "held"
        t = self.now
        if job.get("eligible") and job["eligible"] > t and "Dependency" not in job.get("reason", ""):
            t = float(job["eligible"])
        dep = job.get("dependency") or ""
        for kind, dep_id in re.findall(r"(after\w*|expand):(\d+)", dep):
            p = self.placed.get(dep_id)
            dj = self.state.get("jobs", {}).get(dep_id)
            if p is None:
                if dj is not None:
                    return INF, f"depends on job {dep_id}, which has no planned start"
                continue  # dependency already left the queue: treat as satisfied
            t = max(t, p.start if kind == "after" else p.end)
        return t, ""

    def place(self, job: dict) -> Placement | None:
        jid = str(job["id"])
        earliest, why = self.earliest_allowed(job)
        if earliest == INF:
            self.unplanned[jid] = why
            return None
        parts = self.state.get("partitions", {})
        dur = float(job.get("time_limit") or INFINITE)
        d = job_demand(job)
        need = max(1, int(job.get("nodes") or 1))
        resv = job.get("reservation") or ""
        skip = f"resv:{resv}" if resv else None
        best: Placement | None = None
        reasons = []
        for pname in (job.get("partition") or "").split(","):
            pinfo = parts.get(pname, {})
            if pinfo and ("DOWN" in pinfo.get("state", "") or "INACTIVE" in pinfo.get("state", "")):
                reasons.append(f"partition {pname} is {pinfo.get('state')}")
                continue
            if pinfo and dur < INFINITE and dur > pinfo.get("max_time", INFINITE):
                reasons.append(f"time limit exceeds partition {pname} maximum")
                continue
            cands = self.candidates(job, pname)
            req = set(job.get("req_nodes", []))
            if len(cands) < need or not req <= {c.name for c in cands}:
                reasons.append(f"partition {pname} has {len(cands)} nodes that can ever hold this job, needs {need}")
                continue
            t0 = earliest
            if resv and resv in self.state.get("reservations", {}):
                t0 = max(t0, self.state["reservations"][resv].get("start", t0))
            t = self._earliest(job, cands, t0, dur, d, need, req, skip)
            if t == INF:
                reasons.append(f"no window in partition {pname}")
                continue
            chosen = self._choose(cands, t, dur, d, need, req, skip)
            if best is None or t < best.start:
                best = Placement(jid, t, t + dur, chosen, pname)
        if best is None:
            self.unplanned[jid] = "; ".join(reasons) or "cannot be placed"
            return None
        for nn in best.nodes:
            self.nodes[nn].allocs.append(Alloc(best.start, best.end, d.cpus, d.mem, d.gpus, f"job:{jid}", d.whole))
        for lname, cnt in (job.get("licenses") or {}).items():
            self.pools.setdefault(lname, Pool(cnt)).uses.append((best.start, best.end, cnt, f"job:{jid}"))
        self.placed[jid] = best
        return best

    def _earliest(self, job, cands, t0, dur, d, need, req, skip) -> float:
        t = t0
        lic = job.get("licenses") or {}
        for _ in range(10000):
            nf = {c.name: c.next_fit(t, dur, d, skip) for c in cands}
            if any(nf.get(r, INF) == INF for r in req):
                return INF
            times = sorted(nf.values())
            kth = times[need - 1]
            if req:
                kth = max(kth, max(nf[r] for r in req))
            if kth == INF:
                return INF
            ok = [c for c in cands if c.fits(kth, dur, d, skip)]
            names = {c.name for c in ok}
            if len(ok) >= need and req <= names:
                moved = kth
                for lname, cnt in lic.items():
                    pool = self.pools.get(lname)
                    if pool is None:
                        return INF
                    nt = pool.next_fit(moved, dur, cnt)
                    if nt == INF:
                        return INF
                    moved = max(moved, nt)
                if moved == kth:
                    return kth
                t = moved
                continue
            later = sorted(x for x in nf.values() if x > kth)
            nxt = [c.next_fit(kth + 1e-6, dur, d, skip) for c in cands if c.name not in names]
            step = min([x for x in later + nxt if x > kth] or [INF])
            if step == INF:
                return INF
            t = step
        return INF

    def _choose(self, cands, t, dur, d, need, req, skip) -> list[str]:
        ok = [c for c in cands if c.fits(t, dur, d, skip)]
        ok.sort(key=lambda c: (c.name not in req, c.weight, c.name))
        return [c.name for c in ok[:need]]


# -- scenarios ---------------------------------------------------------------
def apply_scenario(state: dict, scenario: dict) -> dict:
    """Return a changed copy of ``state``. See docs/what-if.md for the keys."""
    from .util import expand_hostlist, parse_duration, parse_when

    st = copy.deepcopy(state)
    now = st["ts"]
    for d in scenario.get("drain", []):
        start = parse_when(d.get("from"), now)
        end = parse_when(d["until"], now) if d.get("until") else INF
        name = d.get("name") or f"scenario-drain-{len(st['reservations'])}"
        st["reservations"][name] = {
            "name": name, "start": start, "end": end if end != INF else now + INFINITE,
            "nodes": expand_hostlist(d["nodes"]), "flags": ["MAINT"], "users": [], "accounts": [],
            "licenses": {}, "partition": "",
        }
    for name in scenario.get("remove_nodes", []):
        for nn in expand_hostlist(name):
            st["nodes"].pop(nn, None)
    for a in scenario.get("add_nodes", []):
        template = st["nodes"][a["like"]]
        for nn in expand_hostlist(a["names"]):
            n = copy.deepcopy(template)
            n.update({"name": nn, "state": "IDLE", "state_flags": [], "alloc_cpus": 0, "alloc_gpus": 0,
                      "alloc_mem_mb": 0, "reason": ""})
            st["nodes"][nn] = n
            for p in st.get("partitions", {}).values():
                if a["like"] in p.get("nodes", []):
                    p["nodes"].append(nn)
    for nn in expand_hostlist(",".join(scenario.get("resume", []))):
        if nn in st["nodes"]:
            st["nodes"][nn].update({"state": "IDLE", "state_flags": [], "reason": ""})
    for jid in scenario.get("cancel", []):
        st["jobs"].pop(str(jid), None)
    for jid, prio in (scenario.get("priority") or {}).items():
        if str(jid) in st["jobs"]:
            st["jobs"][str(jid)]["priority"] = int(prio)
            st["jobs"][str(jid)]["hold"] = int(prio) == 0
    for name, total in (scenario.get("licenses") or {}).items():
        st["licenses"].setdefault(name, {"name": name, "used": 0, "reserved": 0, "free": 0})["total"] = int(total)
    for i, s in enumerate(scenario.get("submit", [])):
        jid = str(s.get("id") or f"new{i + 1}")
        part = s.get("partition") or next(iter(st.get("partitions", {})), "")
        prios = [j["priority"] for j in st["jobs"].values()
                 if j["state"] == "PENDING" and part in j["partition"].split(",") and j["priority"]]
        prio = s.get("priority", "last")
        if prio == "last":
            prio = (min(prios) - 1) if prios else 1
        elif prio == "top":
            prio = (max(prios) + 1) if prios else 1
        nodes = int(s.get("nodes", 1))
        st["jobs"][jid] = {
            "id": jid, "name": s.get("name", "what-if"), "user": s.get("user", "what-if"), "account": "",
            "partition": part, "qos": "", "state": "PENDING", "state_flags": [], "reason": "Priority",
            "priority": max(1, int(prio)), "submit": now, "eligible": now, "start": 0, "end": 0,
            "time_limit": parse_duration(s.get("time", "1h")), "nodes": nodes, "node_list": [],
            "cpus": int(s.get("cpus", nodes)), "mem_mb": int(s.get("mem_mb", 0)), "gpus": int(s.get("gpus", 0)),
            "features": s.get("features", ""), "licenses": s.get("licenses", {}), "dependency": "",
            "reservation": "", "req_nodes": [], "exc_nodes": [], "comment": "", "extra": "",
            "exit_code": 0, "hold": False, "exclusive": bool(s.get("exclusive")), "command": "", "work_dir": "",
        }
    return st


def compare(base: Plan, alt: Plan) -> dict:
    """Per-job start-time change between two plans, pending jobs only."""
    rows = []
    for jid, job in base.state.get("jobs", {}).items():
        if job.get("state") != "PENDING":
            continue
        b, a = base.placed.get(jid), alt.placed.get(jid)
        if jid not in alt.state.get("jobs", {}):
            continue
        row = {"id": jid, "user": job.get("user"), "partition": job.get("partition"),
               "nodes": job.get("nodes"), "gpus": job.get("gpus"),
               "base": b.start if b else None, "alt": a.start if a else None}
        if b and a:
            row["delta"] = a.start - b.start
        elif b and not a:
            row["delta"] = INF
            row["why"] = alt.unplanned.get(jid, "")
        elif a and not b:
            row["delta"] = -INF
        else:
            row["delta"] = 0.0
        rows.append(row)
    delayed = [r for r in rows if r["delta"] > 1]
    sooner = [r for r in rows if r["delta"] < -1]
    finite = sorted(r["delta"] for r in delayed if r["delta"] != INF)
    conflicts = []
    for rname, r in alt.state.get("reservations", {}).items():
        if rname in base.state.get("reservations", {}):
            continue
        rn = set(r.get("nodes", []))
        for jid, p in alt.placed.items():
            if p.note == "running" and rn & set(p.nodes) and p.end > r["start"]:
                conflicts.append({"id": jid, "ends": p.end, "window": rname,
                                  "nodes": sorted(rn & set(p.nodes))})
    return {
        "jobs": rows,
        "delayed": len(delayed),
        "sooner": len(sooner),
        "unplaceable": sum(1 for r in delayed if r["delta"] == INF),
        "median_delay": finite[len(finite) // 2] if finite else 0,
        "max_delay": finite[-1] if finite else 0,
        "node_hours_delayed": sum(r["delta"] * (r["nodes"] or 1) for r in delayed if r["delta"] != INF) / 3600,
        "running_conflicts": conflicts,
        "new_jobs": {jid: (alt.placed[jid].start if jid in alt.placed else None)
                     for jid in alt.state.get("jobs", {}) if jid not in base.state.get("jobs", {})},
    }


def plan(state: dict, depth: int | None = None) -> Plan:
    return Plan(state).run(depth)
