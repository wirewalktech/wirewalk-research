"""Read live state from Slurm and normalise it.

The recorder, explainer and planner all work on the same small dictionaries,
so they can run from a live controller, a saved snapshot, or the event store.
Input is the JSON that ``scontrol show <x> --json`` prints (data_parser
v0.0.40 and later), which is also what slurmrestd returns.
"""
from __future__ import annotations

import json
import os
import subprocess
import time

from .util import INFINITE, expand_hostlist, gpus_from_tres, parse_gres_gpus, parse_tres

KINDS = ("jobs", "nodes", "partitions", "reservations", "licenses")


def num(v, default=None):
    """Unwrap Slurm's ``{"set": true, "infinite": false, "number": 5}`` values."""
    if isinstance(v, dict):
        if v.get("infinite"):
            return float("inf")
        if v.get("set") is False:
            return default
        return v.get("number", default)
    return default if v is None else v


def _flags(v) -> list[str]:
    if v is None:
        return []
    if isinstance(v, str):
        return [x for x in v.replace("+", ",").split(",") if x]
    return [str(x) for x in v]


def _list(v) -> list[str]:
    if v is None or v == "":
        return []
    if isinstance(v, str):
        return [x for x in v.split(",") if x]
    return [str(x) for x in v]


def norm_job(j: dict) -> dict:
    state = _flags(j.get("job_state"))
    limit_min = num(j.get("time_limit"))
    if limit_min is None or limit_min == float("inf"):
        limit = INFINITE
    else:
        limit = int(limit_min) * 60
    req = parse_tres(j.get("tres_req_str"))
    alloc = parse_tres(j.get("tres_alloc_str"))
    node_count = int(num(j.get("node_count"), 0) or 0) or int(req.get("node", 1) or 1)
    cpus = int(num(j.get("cpus"), 0) or 0) or int(req.get("cpu", 1) or 1)
    gpus = int(alloc.get("gres/gpu", 0) or req.get("gres/gpu", 0) or 0)
    if not gpus:
        # Without AccountingStorageTRES=gres/gpu the TRES strings omit GPUs;
        # the per-job, per-node and per-task requests still carry them.
        tasks = int(num(j.get("tasks"), 1) or 1)
        gpus = (parse_gres_gpus(j.get("tres_per_job")) + parse_gres_gpus(j.get("tres_per_node")) * node_count
                + parse_gres_gpus(j.get("tres_per_task")) * tasks)
    mem = alloc.get("mem") or req.get("mem") or 0
    lic = {}
    for item in _list(j.get("licenses")):
        name, _, cnt = item.partition(":")
        lic[name] = int(cnt) if cnt.isdigit() else 1
    return {
        "id": int(j["job_id"]),
        "array_job_id": int(num(j.get("array_job_id"), 0) or 0),
        "name": j.get("name") or "",
        "user": j.get("user_name") or str(j.get("user_id", "")),
        "account": j.get("account") or "",
        "partition": j.get("partition") or "",
        "qos": j.get("qos") or "",
        "state": state[0] if state else "UNKNOWN",
        "state_flags": state[1:],
        "reason": j.get("state_reason") or "None",
        "priority": int(num(j.get("priority"), 0) or 0),
        "submit": int(num(j.get("submit_time"), 0) or 0),
        "eligible": int(num(j.get("eligible_time"), 0) or 0),
        "start": int(num(j.get("start_time"), 0) or 0),
        "end": int(num(j.get("end_time"), 0) or 0),
        "time_limit": limit,
        "nodes": node_count,
        "node_list": expand_hostlist(j.get("nodes")),
        "sched_nodes": expand_hostlist(j.get("scheduled_nodes")),
        "cpus": cpus,
        "mem_mb": int(mem),
        "gpus": gpus,
        "features": j.get("features") or "",
        "licenses": lic,
        "dependency": j.get("dependency") or "",
        "reservation": j.get("resv_name") or "",
        "req_nodes": expand_hostlist(j.get("required_nodes")),
        "exc_nodes": expand_hostlist(j.get("excluded_nodes")),
        "comment": j.get("comment") or "",
        "extra": j.get("extra") or "",
        "exit_code": _exit(j.get("exit_code")),
        "hold": bool(j.get("hold")) or int(num(j.get("priority"), 1) or 0) == 0,
        "exclusive": "EXCLUSIVE" in _flags(j.get("shared")) or "user" in _flags(j.get("shared")),
        "command": j.get("command") or "",
        "work_dir": j.get("current_working_directory") or "",
    }


def _exit(v):
    if isinstance(v, dict):
        return num(v.get("return_code"), 0)
    return v


def norm_node(n: dict) -> dict:
    tres = parse_tres(n.get("tres"))
    used = parse_tres(n.get("tres_used"))
    gpus = int(tres.get("gres/gpu", 0)) or parse_gres_gpus(n.get("gres"))
    used_gpus = int(used.get("gres/gpu", 0)) or parse_gres_gpus(n.get("gres_used"))
    states = [s.upper() for s in _flags(n.get("state"))]
    return {
        "name": n.get("name") or n.get("hostname"),
        "state": states[0] if states else "UNKNOWN",
        "state_flags": states[1:],
        "cpus": int(num(n.get("cpus"), 0) or 0),
        "alloc_cpus": int(num(n.get("alloc_cpus"), 0) or 0),
        "mem_mb": int(num(n.get("real_memory"), 0) or 0),
        "alloc_mem_mb": int(num(n.get("alloc_memory"), 0) or 0),
        "gpus": gpus,
        "alloc_gpus": used_gpus,
        "partitions": _list(n.get("partitions")),
        "features": _list(n.get("active_features") or n.get("features")),
        "reason": n.get("reason") or "",
        "weight": int(num(n.get("weight"), 1) or 1),
        "extra": n.get("extra") or "",
    }


def norm_partition(p: dict) -> dict:
    nodes = p.get("nodes") or {}
    conf = nodes.get("configured") if isinstance(nodes, dict) else nodes
    maxes = p.get("maximums") or {}
    max_time = num(maxes.get("time"))
    prio = p.get("priority") or {}
    part = p.get("partition") or {}
    return {
        "name": p.get("name"),
        "nodes": expand_hostlist(conf),
        "state": ",".join(_flags(part.get("state"))) or "UP",
        "max_time": INFINITE if max_time in (None, float("inf")) else int(max_time) * 60,
        "priority_tier": int(num(prio.get("tier"), 1) or 1),
    }


def norm_reservation(r: dict) -> dict:
    lic = {}
    for item in _list(r.get("licenses")):
        name, _, cnt = item.partition(":")
        lic[name] = int(cnt) if cnt.isdigit() else 1
    return {
        "name": r.get("name"),
        "start": int(num(r.get("start_time"), 0) or 0),
        "end": int(num(r.get("end_time"), 0) or 0),
        "nodes": expand_hostlist(r.get("node_list")),
        "flags": _flags(r.get("flags")),
        "users": _list(r.get("users")),
        "accounts": _list(r.get("accounts")),
        "licenses": lic,
        "partition": r.get("partition") or "",
    }


def norm_license(l: dict) -> dict:
    return {
        "name": l.get("LicenseName") or l.get("name"),
        "total": int(num(l.get("Total", l.get("total")), 0) or 0),
        "used": int(num(l.get("Used", l.get("used")), 0) or 0),
        "reserved": int(num(l.get("Reserved", l.get("reserved")), 0) or 0),
        "free": int(num(l.get("Free", l.get("free")), 0) or 0),
    }


_NORM = {
    "jobs": ("jobs", norm_job, "id"),
    "nodes": ("nodes", norm_node, "name"),
    "partitions": ("partitions", norm_partition, "name"),
    "reservations": ("reservations", norm_reservation, "name"),
    "licenses": ("licenses", norm_license, "name"),
}


def normalise(raw: dict, ts: float | None = None) -> dict:
    """Turn ``{"jobs": <scontrol json>, "nodes": ...}`` into a state dict."""
    state = {"ts": ts or time.time()}
    for kind, (key, fn, idkey) in _NORM.items():
        doc = raw.get(kind) or {}
        items = doc.get(key, []) if isinstance(doc, dict) else doc
        out = {}
        for item in items or []:
            rec = fn(item)
            if rec.get(idkey) is not None:
                out[str(rec[idkey])] = rec
        state[kind] = out
    return state


def scontrol_json(what: str, scontrol: str = "scontrol", timeout: int = 60) -> dict:
    cmd = [scontrol, "show", what, "--json"]
    res = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
    if res.returncode != 0:
        raise RuntimeError(f"{' '.join(cmd)} failed: {res.stderr.strip()}")
    return json.loads(res.stdout)


def collect_live(scontrol: str | None = None) -> dict:
    """One full snapshot from the controller."""
    scontrol = scontrol or os.environ.get("WWSLURM_SCONTROL", "scontrol")
    raw = {}
    t0 = int(time.time())  # whole seconds, so "--at <that second>" includes this sample
    for what in ("jobs", "nodes", "partitions", "reservations", "licenses"):
        try:
            raw[what] = scontrol_json(what, scontrol)
        except (RuntimeError, json.JSONDecodeError):
            if what in ("jobs", "nodes"):
                raise
            raw[what] = {}
    return normalise(raw, ts=t0)


def load_snapshot(path: str) -> dict:
    """Load a snapshot file: either normalised state or raw scontrol JSON by kind."""
    with open(path) as fh:
        doc = json.load(fh)
    if "ts" in doc and isinstance(doc.get("jobs"), dict) and "jobs" not in doc["jobs"]:
        for k in KINDS:
            doc.setdefault(k, {})
        return doc
    return normalise(doc, ts=doc.get("ts"))


def save_snapshot(state: dict, path: str) -> None:
    with open(path, "w") as fh:
        json.dump(state, fh, indent=1, sort_keys=True)
