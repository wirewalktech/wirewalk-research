"""Node trust score: a decaying record of how much each node has misbehaved.

A node's score starts at 100. Every fault takes points off, weighted by how
serious it is, and each fault's effect halves every ``half_life`` days. The
score maps to a tier, and the tier is pushed into Slurm as a node weight (so
the scheduler picks trusted nodes first) and a feature (so long jobs can ask
for ``--constraint=ww_trusted`` and retryable jobs can soak the rest).
"""
from __future__ import annotations

import json
import math
import re
import subprocess
import time

# Points per fault. Tune these to your fleet; the defaults rank faults, they
# are not a measured failure model.
DEFAULT_WEIGHTS = {
    "xid_fatal": 40,        # 48 double-bit ECC, 79 fell off the bus, 74 NVLink, 94/95 ECC, 119/120 GSP
    "xid_memory": 20,       # 63/64 row remap / page retirement events
    "xid_other": 4,         # mostly application faults (13, 31, 43, 45)
    "ecc_uncorrected": 40,
    "mce_uncorrected": 40,  # machine check with the UC bit set
    "mce_corrected": 2,
    "ecc_corrected": 2,
    "link_flap": 10,
    "thermal": 6,
    "node_fail": 30,        # a job ended NODE_FAIL on this node
    "went_down": 25,        # node state moved to DOWN
    "drained": 8,           # an admin or health check drained it
    "not_responding": 15,
}
XID_FATAL = {48, 74, 79, 94, 95, 119, 120}
XID_MEMORY = {63, 64}
TIERS = [(80, "ww_trusted"), (50, "ww_probation"), (0, "ww_suspect")]
TIER_WEIGHT = {"ww_trusted": 0, "ww_probation": 500, "ww_suspect": 5000}

LOG_PATTERNS = [
    (re.compile(r"NVRM: Xid \([^)]*\): (\d+)"), "xid"),
    (re.compile(r"EDAC .*\bUE\b|Hardware Error.*[Uu]ncorrected|uncorrectable (?:memory )?error", re.I), "ecc_uncorrected"),
    (re.compile(r"EDAC .*\bCE\b|corrected (?:memory )?error", re.I), "ecc_corrected"),
    (re.compile(r"(?:mlx5_core|ib\d|infiniband).*[Ll]ink (?:is )?[Dd]own|Link down", re.I), "link_flap"),
    (re.compile(r"thermal throttl|temperature above threshold|cpu clock throttled", re.I), "thermal"),
]


def classify_log_line(line: str) -> str | None:
    for rx, kind in LOG_PATTERNS:
        m = rx.search(line)
        if not m:
            continue
        if kind == "xid":
            x = int(m.group(1))
            return "xid_fatal" if x in XID_FATAL else "xid_memory" if x in XID_MEMORY else "xid_other"
        return kind
    return None


def events_from_log(lines, node: str, ts_fn=None, now: float | None = None) -> list[dict]:
    """Scan kernel/syslog lines for one node. ``ts_fn(line)`` may return an epoch."""
    now = now or time.time()
    out = []
    for line in lines:
        kind = classify_log_line(line)
        if kind:
            ts = ts_fn(line) if ts_fn else None
            out.append({"ts": ts or now, "node": node, "kind": kind, "detail": line.strip()[:160]})
    return out


def events_from_store(store, since: float = 0) -> list[dict]:
    """Derive fault events from the recorder's history."""
    out = []
    for ts, kind, eid, field, old, new in store.events(since=since):
        if kind == "nodes" and field == "state" and new in ("DOWN", "FAIL") and old not in ("DOWN", "FAIL"):
            out.append({"ts": ts, "node": eid, "kind": "went_down", "detail": f"{old} -> {new}"})
        elif kind == "nodes" and field == "state_flags":
            o, n = set(json.loads(old or "[]")), set(json.loads(new or "[]"))
            if "DRAIN" in n - o:
                out.append({"ts": ts, "node": eid, "kind": "drained", "detail": "drain flag set"})
            if "NOT_RESPONDING" in n - o:
                out.append({"ts": ts, "node": eid, "kind": "not_responding", "detail": "stopped responding"})
        elif kind == "jobs" and field == "state" and new == "NODE_FAIL":
            job = store.last_version("jobs", eid, ts) or {}
            for nn in job.get("node_list", []):
                out.append({"ts": ts, "node": nn, "kind": "node_fail", "detail": f"job {eid} ended NODE_FAIL"})
    return out


def load_jsonl(path: str) -> list[dict]:
    out = []
    with open(path) as fh:
        for line in fh:
            line = line.strip()
            if line:
                out.append(json.loads(line))
    return out


def score(events: list[dict], now: float | None = None, half_life_days: float = 14.0,
          weights: dict | None = None) -> dict[str, dict]:
    """Return ``{node: {"score": 0-100, "penalty": x, "tier": name, "events": n, "worst": kind}}``."""
    now = now or time.time()
    w = dict(DEFAULT_WEIGHTS)
    w.update(weights or {})
    acc: dict[str, dict] = {}
    for e in events:
        age_days = max(0.0, (now - float(e["ts"])) / 86400)
        pts = float(e.get("weight", w.get(e["kind"], 5))) * 0.5 ** (age_days / half_life_days)
        a = acc.setdefault(e["node"], {"penalty": 0.0, "events": 0, "by_kind": {}})
        a["penalty"] += pts
        a["events"] += 1
        a["by_kind"][e["kind"]] = a["by_kind"].get(e["kind"], 0.0) + pts
    out = {}
    for node, a in acc.items():
        s = 100.0 * math.exp(-a["penalty"] / 60.0)
        out[node] = {"score": round(s, 1), "penalty": round(a["penalty"], 2), "tier": tier_for(s),
                     "events": a["events"], "worst": max(a["by_kind"], key=a["by_kind"].get)}
    return out


def tier_for(s: float) -> str:
    for floor, name in TIERS:
        if s >= floor:
            return name
    return TIERS[-1][1]


def days_until(penalty: float, target_score: float, half_life_days: float = 14.0) -> float:
    """Days of clean running before the score climbs back to ``target_score``."""
    need = -60.0 * math.log(target_score / 100.0)
    if penalty <= need:
        return 0.0
    return half_life_days * math.log2(penalty / need)


def commands(scores: dict, nodes: dict, base_weight: int = 1) -> list[list[str]]:
    """scontrol commands that bring each node's weight and trust feature in line.

    ``nodes`` is the normalised node table (for current features and weight).
    Nodes with no recorded faults are treated as trusted.
    """
    out = []
    tiers = {t for _, t in TIERS}
    for name, n in sorted(nodes.items()):
        tier = scores.get(name, {}).get("tier", "ww_trusted")
        feats = [f for f in n.get("features", []) if f not in tiers and f]
        want_feats = feats + [tier]
        want_weight = base_weight + TIER_WEIGHT[tier]
        args = []
        if set(n.get("features", [])) != set(want_feats):
            fl = ",".join(want_feats)
            args += [f"AvailableFeatures={fl}", f"ActiveFeatures={fl}"]
        if n.get("weight", 1) != want_weight:
            args.append(f"Weight={want_weight}")
        if args:
            out.append(["scontrol", "update", f"NodeName={name}"] + args)
    return out


def apply(cmds: list[list[str]], scontrol: str = "scontrol") -> list[str]:
    errors = []
    for c in cmds:
        res = subprocess.run([scontrol] + c[1:], capture_output=True, text=True)
        if res.returncode != 0:
            errors.append(f"{' '.join(c)}: {(res.stderr or res.stdout).strip()}")
    return errors
