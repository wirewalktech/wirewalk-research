"""Explain why a job is waiting, as a chain of concrete causes."""
from __future__ import annotations

import re

from .planner import INF, Plan, job_demand, node_usable, features_ok, priority_key
from .util import compress_hostlist, fmt_dur, fmt_time

# What Slurm's reason codes mean in plain words. Prefix matches cover the
# long families (QOSMax*, AssocGrp*, ...).
REASONS = [
    ("JobHeldAdmin", "An administrator put this job on hold. It will not start until they release it."),
    ("JobHeldUser", "You (or a script) put this job on hold. Release it with: scontrol release {id}"),
    ("BeginTime", "The job asked not to start before {eligible}."),
    ("DependencyNeverSatisfied", "A job this one depends on failed or was cancelled, so the dependency can never be met."),
    ("Dependency", "The job is waiting for other jobs to finish: {dependency}"),
    ("PartitionDown", "The partition {partition} is down. Nothing in it will start until an administrator brings it up."),
    ("PartitionInactive", "The partition {partition} is inactive."),
    ("PartitionNodeLimit", "The job asks for more nodes than partition {partition} allows or has."),
    ("PartitionTimeLimit", "The job's time limit is longer than partition {partition} allows."),
    ("ReqNodeNotAvail", "Nodes the job needs are down, drained, or reserved."),
    ("Reservation", "The job is tied to reservation {reservation} and is waiting for it."),
    ("Licenses", "The job is waiting for licenses: {licenses}"),
    ("BadConstraints", "No node has the features the job asked for ({features})."),
    ("NodeDown", "A node the job needs is down."),
    ("Nodes_required_for_job_are_DOWN", "Nodes the job needs are down, drained or not responding."),
    ("QOSMax", "A per-job or per-user limit on QOS {qos} is reached ({reason}). The job waits until running work under that limit finishes."),
    ("QOSGrp", "The group limit on QOS {qos} is reached ({reason}). All jobs in that QOS share it."),
    ("QOSMin", "The job is smaller than QOS {qos} allows ({reason})."),
    ("QOS", "A QOS {qos} limit is holding the job ({reason})."),
    ("AssocGrp", "The limit on account {account} is reached ({reason}). Jobs in that account share it."),
    ("AssocMax", "A per-job limit on account {account} is exceeded ({reason})."),
    ("Assoc", "An account limit is holding the job ({reason})."),
    ("MaxMemPerLimit", "The job asks for more memory per CPU or node than the configuration allows."),
    ("InvalidAccount", "The job's account is not valid for this user or partition."),
    ("InvalidQOS", "The job's QOS is not valid for this user or partition."),
    ("launch_failed_requeued_held", "The job failed to launch, was requeued and is now held. An administrator needs to look at it."),
    ("Resources", "The job is next in line for its resources and is waiting for them to free up."),
    ("Priority", "Higher-priority jobs are ahead of this one."),
    ("None", "The scheduler has not evaluated this job yet."),
]
LIMIT_FAMILIES = ("QOS", "Assoc", "MaxMemPerLimit", "Invalid")


def reason_text(job: dict) -> str:
    reason = job.get("reason", "None")
    for key, text in REASONS:
        if reason.startswith(key):
            vals = dict(job)
            vals["eligible"] = fmt_time(job.get("eligible"))
            vals["licenses"] = ", ".join(f"{k}:{v}" for k, v in job.get("licenses", {}).items()) or "-"
            return text.format(**vals)
    return f"Slurm reports reason {reason}."


def explain(state: dict, job_id, depth: int | None = None, history: list | None = None) -> dict:
    """Return a structured explanation for one job."""
    jid = str(job_id)
    job = state.get("jobs", {}).get(jid)
    if job is None:
        return {"id": jid, "found": False, "lines": [f"Job {jid} is not in the queue at {fmt_time(state['ts'])}."]}
    out: dict = {"id": jid, "found": True, "state": job["state"], "reason": job["reason"], "lines": []}
    L = out["lines"]
    need = max(1, job["nodes"])
    L.append(f"Job {jid} ({job['name'] or 'unnamed'}) by {job['user']}: {job['state']}, "
             f"asks for {need} node(s), {job['cpus']} CPU(s), {job['gpus']} GPU(s), "
             f"limit {fmt_dur(job['time_limit'])}, partition {job['partition']}.")
    if job["state"] != "PENDING":
        if job.get("node_list"):
            L.append(f"It is on {compress_hostlist(job['node_list'])} since {fmt_time(job['start'])}.")
        return out
    L.append(f"Waiting {fmt_dur(state['ts'] - (job.get('submit') or state['ts']))}. "
             f"Slurm reason: {job['reason']}. {reason_text(job)}")

    # Node census: what happens to each node in the job's partitions.
    d = job_demand(job)
    census = {"total": 0, "wrong_shape": [], "missing_feature": [], "unusable": {}, "excluded": [],
              "busy": [], "free_now": []}
    parts = (job.get("partition") or "").split(",")
    full = Plan(state).run(depth)
    for name, n in sorted(state.get("nodes", {}).items()):
        if not (set(parts) & (set(n.get("partitions", [])) | full.nodes[name].partitions)):
            continue
        census["total"] += 1
        if name in job.get("exc_nodes", []):
            census["excluded"].append(name)
        elif not features_ok(job.get("features", ""), set(n.get("features", []))):
            census["missing_feature"].append(name)
        elif d.cpus > n["cpus"] or d.gpus > n["gpus"] or (n["mem_mb"] and d.mem > n["mem_mb"]):
            census["wrong_shape"].append(name)
        elif not node_usable(n):
            key = "+".join([n["state"]] + n.get("state_flags", []))
            if n.get("reason"):
                key += f" ({n['reason']})"
            census["unusable"].setdefault(key, []).append(name)
        else:
            free_c = n["cpus"] - n.get("alloc_cpus", 0)
            free_g = n["gpus"] - n.get("alloc_gpus", 0)
            if free_c >= d.cpus and free_g >= d.gpus and not (d.whole and n.get("alloc_cpus", 0)):
                census["free_now"].append(name)
            else:
                census["busy"].append(name)
    out["census"] = census
    usable = len(census["busy"]) + len(census["free_now"])
    L.append(f"Partition {job['partition']} has {census['total']} node(s). {usable} can run this job"
             f" ({len(census['free_now'])} have room right now, {len(census['busy'])} are busy).")
    if census["wrong_shape"]:
        L.append(f"  {len(census['wrong_shape'])} too small for the per-node request "
                 f"({int(d.cpus)} CPU, {int(d.gpus)} GPU, {int(d.mem)} MB): {compress_hostlist(census['wrong_shape'])}")
    if census["missing_feature"]:
        L.append(f"  {len(census['missing_feature'])} lack feature '{job['features']}': "
                 f"{compress_hostlist(census['missing_feature'])}")
    for key, names in census["unusable"].items():
        L.append(f"  {len(names)} out of service, {key}: {compress_hostlist(names)}")
    if usable < need:
        L.append(f"Only {usable} node(s) can ever hold this job and it needs {need}. "
                 "It cannot start until nodes return to service or the request changes.")

    if any(job["reason"].startswith(f) for f in LIMIT_FAMILIES):
        same = [j for j in state["jobs"].values() if j["state"] == "RUNNING" and
                (j["user"] == job["user"] if "PerUser" in job["reason"] or "PU" in job["reason"]
                 else (j["qos"] == job["qos"] if job["reason"].startswith("QOS") else j["account"] == job["account"]))]
        if same:
            same.sort(key=lambda j: j["start"] + j["time_limit"])
            tot_c, tot_g = sum(j["cpus"] for j in same), sum(j["gpus"] for j in same)
            L.append(f"Running work counted against that limit: {len(same)} job(s), {tot_c} CPU(s), {tot_g} GPU(s). "
                     f"The first to reach its time limit is job {same[0]['id']} at "
                     f"{fmt_time(same[0]['start'] + same[0]['time_limit'])}.")
        L.append("The planner does not model accounting limits, so the start estimate below assumes the limit clears.")

    # Dependencies in detail.
    for kind, dep_id in re.findall(r"(after\w*):(\d+)", job.get("dependency") or ""):
        dj = state["jobs"].get(dep_id)
        if dj:
            p = full.placed.get(dep_id)
            when = f", expected to end by {fmt_time(p.end)}" if p else ""
            L.append(f"  {kind}:{dep_id} is {dj['state']} ({dj['reason']}){when}.")
        else:
            L.append(f"  {kind}:{dep_id} is no longer in the queue.")

    placed = full.placed.get(jid)
    out["predicted_start"] = placed.start if placed else None
    if placed is None:
        L.append(f"No start time can be planned: {full.unplanned.get(jid, 'unknown')}.")
        return out

    # Would it start now if nothing were ahead of it?
    alone_state = dict(state)
    alone_state["jobs"] = {k: v for k, v in state["jobs"].items() if v["state"] != "PENDING" or k == jid}
    alone = Plan(alone_state).run()
    alone_p = alone.placed.get(jid)
    out["start_if_first"] = alone_p.start if alone_p else None
    wait = placed.start - state["ts"]
    if wait <= 1:
        L.append("The plan has room for it now. It should start on the next scheduling pass, on "
                 f"{compress_hostlist(placed.nodes)}.")
        return out
    L.append(f"Planned start: {fmt_time(placed.start)} (in {fmt_dur(wait)}) on {compress_hostlist(placed.nodes)}.")

    # What frees the nodes it will use.
    waiting_on = {}
    for nn in placed.nodes:
        for a in full.nodes[nn].allocs:
            if a.who != f"job:{jid}" and a.start <= placed.start - 1 and a.end > state["ts"] and \
                    abs(a.end - placed.start) < 1:
                waiting_on.setdefault(a.who, []).append(nn)
    for who, nodes in sorted(waiting_on.items()):
        L.append(f"  It starts when {_who(who, state, full)} releases {compress_hostlist(nodes)}.")
    out["waiting_on"] = waiting_on

    if alone_p and alone_p.start + 1 < placed.start:
        ahead = _jobs_ahead(state, full, job, placed)
        out["ahead"] = [a["id"] for a in ahead]
        gain = placed.start - alone_p.start
        L.append(f"If it were first in line it would start {fmt_time(alone_p.start)}"
                 f"{' (now)' if alone_p.start - state['ts'] < 1 else ''}; "
                 f"{fmt_dur(gain)} of the wait comes from {len(ahead)} higher-priority job(s) "
                 "planned on nodes it could use:")
        for a in ahead[:8]:
            L.append(f"    job {a['id']} ({a['user']}, priority {a['priority']}, {a['nodes']} node(s)) "
                     f"planned {fmt_time(a['start'])} to {fmt_time(a['end'])}")
        if len(ahead) > 8:
            L.append(f"    and {len(ahead) - 8} more")
    else:
        L.append("Priority is not the cause: even first in line it would wait for those resources.")

    if history:
        changes = [h for h in history if h[1] in ("reason", "priority", "state")][-6:]
        if changes:
            L.append("Recent recorded changes:")
            for ts, field, old, new in changes:
                L.append(f"    {fmt_time(ts)}  {field}: {old} -> {new}")
    return out


def _who(who: str, state: dict, plan: Plan) -> str:
    kind, _, ident = who.partition(":")
    if kind == "job":
        j = state["jobs"].get(ident, {})
        status = "running" if j.get("state") == "RUNNING" else "planned ahead"
        p = plan.placed.get(ident)
        return (f"job {ident} ({j.get('user', '?')}, {status}, reaches its limit "
                f"{fmt_time(p.end) if p else '?'})")
    if kind == "resv":
        return f"reservation {ident}"
    return who


def _jobs_ahead(state: dict, plan: Plan, job: dict, placed) -> list[dict]:
    parts = state.get("partitions", {})
    mine = priority_key(job, parts)
    cand = {n.name for p in (job.get("partition") or "").split(",") for n in plan.candidates(job, p)}
    out = []
    for jid in plan.order:
        j = state["jobs"][jid]
        if priority_key(j, parts) >= mine:
            continue
        p = plan.placed.get(jid)
        if not p or not (cand & set(p.nodes)) or p.start >= placed.start:
            continue
        out.append({"id": jid, "user": j["user"], "priority": j["priority"], "nodes": j["nodes"],
                    "start": p.start, "end": p.end})
    out.sort(key=lambda a: a["start"])
    return out
