"""Tide controller for Slinky: move GPU nodes between Slurm and inference.

On a Kubernetes cluster running the Slinky slurm-operator, Slurm compute nodes
are pods in a NodeSet. The tide controller watches the Slurm queue. When
training demand is low it shrinks the NodeSet and gives the freed GPU nodes
to an inference Deployment; when the queue deepens it takes them back.

The decision is a pure function (``decide``) so the policy can be tested and
replayed against recorded queue history. Actuation is two ``kubectl scale``
calls; the operator drains a Slurm node before its pod is removed.
"""
from __future__ import annotations

import json
import math
import subprocess
import time

from .planner import node_usable

WAITING_REASONS = ("Resources", "Priority")


def demand(state: dict, partition: str) -> dict:
    """GPU nodes Slurm is using, could use, and has idle in one partition."""
    nodes = [n for n in state["nodes"].values() if partition in n.get("partitions", []) and n.get("gpus")]
    usable = [n for n in nodes if node_usable(n)]
    idle = [n for n in usable if n.get("alloc_cpus", 0) == 0 and n.get("alloc_gpus", 0) == 0]
    pending_nodes = 0
    for j in state["jobs"].values():
        if j["state"] == "PENDING" and partition in j["partition"].split(",") and \
                j["reason"].startswith(WAITING_REASONS) and not j.get("hold"):
            pending_nodes += max(1, j["nodes"])
    return {"nodes": len(nodes), "usable": len(usable), "idle": len(idle), "busy": len(usable) - len(idle),
            "pending_nodes": pending_nodes}


def decide(d: dict, cfg: dict, memo: dict, now: float | None = None) -> dict:
    """Pick the Slurm NodeSet size and the inference replica count.

    cfg keys: ``pool`` (GPU nodes shared by both), ``slurm_min``, ``inference_min``,
    ``inference_max``, ``headroom`` (idle Slurm nodes to keep), ``step`` (max nodes
    moved per decision), ``cooldown`` (seconds between moves toward inference),
    ``nodes_per_replica``.
    """
    now = now or time.time()
    pool = int(cfg["pool"])
    npr = max(1, int(cfg.get("nodes_per_replica", 1)))
    inf_min = int(cfg.get("inference_min", 0)) * npr
    inf_max = int(cfg.get("inference_max", pool)) * npr
    slurm_min = int(cfg.get("slurm_min", 0))
    cur = int(memo.get("slurm_nodes", d["nodes"]))
    want = d["busy"] + d["pending_nodes"] + int(cfg.get("headroom", 1))
    want = max(slurm_min, pool - inf_max, min(want, pool - inf_min))
    step = int(cfg.get("step", 2))
    reason = "steady"
    if want > cur:
        new = min(want, cur + step)  # Slurm needs nodes: move at once
        reason = f"queue needs {d['pending_nodes']} more node(s)"
        memo["last_grow"] = now
    elif want < cur:
        since = now - max(memo.get("last_grow", 0), memo.get("last_shrink", 0))
        releasable = min(cur - want, d["idle"], step)
        if since < int(cfg.get("cooldown", 600)):
            new, reason = cur, f"cooling down ({int(since)}s since last move)"
        elif releasable <= 0:
            new, reason = cur, "no idle Slurm nodes to release"
        else:
            new = cur - releasable
            reason = f"{d['idle']} idle node(s), nothing waiting"
            memo["last_shrink"] = now
    else:
        new = cur
    memo["slurm_nodes"] = new
    return {"slurm_nodes": new, "inference_replicas": (pool - new) // npr, "was": cur, "reason": reason,
            "changed": new != cur}


def kubectl_commands(dec: dict, cfg: dict) -> list[list[str]]:
    ns_s = cfg.get("slurm_namespace", "slurm")
    ns_i = cfg.get("inference_namespace", "default")
    grow_slurm = dec["slurm_nodes"] > dec["was"]
    scale_slurm = ["kubectl", "-n", ns_s, "scale", f"nodesets.slinky.slurm.net/{cfg['nodeset']}",
                   f"--replicas={dec['slurm_nodes']}"]
    scale_inf = ["kubectl", "-n", ns_i, "scale", f"deployment/{cfg['inference_deployment']}",
                 f"--replicas={dec['inference_replicas']}"]
    # Free the nodes on the losing side first so the gaining side has somewhere to land.
    return [scale_inf, scale_slurm] if grow_slurm else [scale_slurm, scale_inf]


def pods_by_node(kubectl_json: str, job_annotation: str | None = None) -> dict[str, list[dict]]:
    """Group ``kubectl get pods -A -o json`` output by node name.

    ``job_annotation`` names a pod annotation holding a Slurm job id, for sites that set one.
    """
    out: dict[str, list[dict]] = {}
    for p in json.loads(kubectl_json).get("items", []):
        node = p.get("spec", {}).get("nodeName")
        if not node:
            continue
        gpus = 0
        for c in p.get("spec", {}).get("containers", []):
            lim = (c.get("resources") or {}).get("limits") or {}
            gpus += int(lim.get("nvidia.com/gpu", 0) or 0)
        out.setdefault(node, []).append({
            "namespace": p["metadata"].get("namespace"), "name": p["metadata"].get("name"),
            "phase": p.get("status", {}).get("phase"), "gpus": gpus,
            "owner": (p["metadata"].get("ownerReferences") or [{}])[0].get("kind", ""),
            "slurm_job": (p["metadata"].get("annotations") or {}).get(job_annotation, "") if job_annotation else "",
        })
    return out


def workloads(state: dict, pods: dict[str, list[dict]], node_map: dict[str, str] | None = None) -> list[dict]:
    """One table of everything using GPUs: Slurm jobs and Kubernetes pods, keyed by physical node.

    ``node_map`` maps Slurm node names to Kubernetes node names when they differ.
    """
    node_map = node_map or {}
    rows = []
    for j in state["jobs"].values():
        if j["state"] != "RUNNING":
            continue
        for nn in j["node_list"]:
            rows.append({"node": node_map.get(nn, nn), "kind": "slurm", "id": str(j["id"]), "owner": j["user"],
                         "name": j["name"], "gpus": math.ceil(j["gpus"] / max(1, j["nodes"]))})
    for node, plist in pods.items():
        for p in plist:
            if p["gpus"] or p["slurm_job"]:
                rows.append({"node": node, "kind": "pod", "id": f"{p['namespace']}/{p['name']}",
                             "owner": p["owner"], "name": p["name"], "gpus": p["gpus"]})
    rows.sort(key=lambda r: (r["node"], r["kind"], r["id"]))
    return rows


def apply(cmds: list[list[str]]) -> list[str]:
    errors = []
    for c in cmds:
        res = subprocess.run(c, capture_output=True, text=True)
        if res.returncode != 0:
            errors.append(f"{' '.join(c)}: {res.stderr.strip()}")
            break  # never grow one side if shrinking the other failed
    return errors
