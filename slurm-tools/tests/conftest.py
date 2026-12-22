import os
import sys

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

NOW = 1_800_000_000


def node(name, cpus=32, mem=128000, gpus=4, state="IDLE", flags=(), parts=("gpu",), feats=("a100",), reason="",
         alloc_cpus=0, alloc_gpus=0, weight=1):
    return {"name": name, "state": state, "state_flags": list(flags), "cpus": cpus, "alloc_cpus": alloc_cpus,
            "mem_mb": mem, "alloc_mem_mb": 0, "gpus": gpus, "alloc_gpus": alloc_gpus, "partitions": list(parts),
            "features": list(feats), "reason": reason, "weight": weight, "extra": ""}


def job(jid, state="PENDING", nodes=1, cpus=None, gpus=0, limit=3600, prio=100, part="gpu", node_list=(),
        start=0, reason=None, user="alice", mem=0, **kw):
    j = {"id": jid, "array_job_id": 0, "name": f"job{jid}", "user": user, "account": "lab", "partition": part,
         "qos": "normal", "state": state, "state_flags": [], "priority": prio, "submit": NOW - 600,
         "eligible": NOW - 600, "start": start, "end": 0, "time_limit": limit, "nodes": nodes,
         "node_list": list(node_list), "sched_nodes": [], "cpus": cpus if cpus is not None else nodes,
         "mem_mb": mem, "gpus": gpus, "features": "", "licenses": {}, "dependency": "", "reservation": "",
         "req_nodes": [], "exc_nodes": [], "comment": "", "extra": "", "exit_code": 0, "hold": False,
         "exclusive": False, "command": "", "work_dir": "",
         "reason": reason or ("None" if state == "RUNNING" else "Priority")}
    j.update(kw)
    return j


def make_state(nodes, jobs, reservations=None, licenses=None, partitions=None, ts=NOW):
    parts = partitions or {}
    if not parts:
        for n in nodes:
            for p in n["partitions"]:
                parts.setdefault(p, {"name": p, "nodes": [], "state": "UP", "max_time": 10 ** 9,
                                     "priority_tier": 1})["nodes"].append(n["name"])
    return {"ts": ts, "nodes": {n["name"]: n for n in nodes}, "jobs": {str(j["id"]): j for j in jobs},
            "partitions": parts, "reservations": reservations or {}, "licenses": licenses or {}}


@pytest.fixture
def four_gpu_nodes():
    return [node(f"gpu{i:02d}") for i in range(1, 5)]
