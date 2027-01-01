"""Per-job power on a compute node, from counters the node already has.

No kernel probe is needed for this one. CPU and memory power come from the
RAPL energy counters under /sys/class/powercap and are split between jobs by
the CPU time each job's cgroup used in the interval. GPU power comes from
nvidia-smi and goes to the job whose processes are on that GPU.

What this is not: a wall-socket reading. Fans, power supplies, drives, NICs
and the BMC are outside RAPL and nvidia-smi. Expect the sum to be 10 to 25
percent under what a PDU reports, by an amount that is steady for a given
node type; calibrate the ``overhead`` factor against a PDU once.
"""
from __future__ import annotations

import glob
import json
import os
import re
import socket
import subprocess
import time

POWERCAP = "/sys/class/powercap"


def read_rapl(root: str = POWERCAP) -> dict[str, tuple[int, int]]:
    """{zone: (energy_uj, max_energy_range_uj)} for package zones and their DRAM subzones.

    Core and uncore subzones are inside the package figure and are skipped so
    nothing is counted twice. DRAM is separate from the package on servers.
    """
    out = {}
    for zone in sorted(glob.glob(os.path.join(root, "intel-rapl:*"))):
        base = os.path.basename(zone)
        try:
            name = open(os.path.join(zone, "name")).read().strip()
            energy = int(open(os.path.join(zone, "energy_uj")).read())
            rng = int(open(os.path.join(zone, "max_energy_range_uj")).read())
        except (OSError, ValueError):
            continue
        is_sub = base.count(":") >= 2
        if (not is_sub and name.startswith("package")) or (is_sub and name == "dram"):
            out[f"{base}/{name}"] = (energy, rng)
    return out


def rapl_watts(prev: dict, cur: dict, seconds: float) -> float:
    """Average watts between two ``read_rapl`` samples, handling counter wrap."""
    if seconds <= 0:
        return 0.0
    joules = 0.0
    for zone, (energy, rng) in cur.items():
        if zone not in prev:
            continue
        delta = energy - prev[zone][0]
        if delta < 0:
            delta += rng
        joules += delta / 1e6
    return joules / seconds


def read_cpu_usec(scope_path: str, cgroot: str) -> tuple[dict[str, int], int]:
    """CPU time used so far by each job cgroup, and by the whole node (microseconds)."""
    def usage(path: str) -> int:
        try:
            for line in open(os.path.join(path, "cpu.stat")):
                if line.startswith("usage_usec"):
                    return int(line.split()[1])
        except OSError:
            pass
        return 0

    jobs = {}
    for path in glob.glob(os.path.join(scope_path, "job_*")):
        m = re.search(r"job_(\d+)$", path)
        if m:
            jobs[m.group(1)] = usage(path)
    return jobs, usage(cgroot)


def job_of_pid(pid: int | str, proc: str = "/proc") -> str | None:
    try:
        text = open(os.path.join(proc, str(pid), "cgroup")).read()
    except OSError:
        return None
    m = re.search(r"/job_(\d+)(?:/|$)", text, re.M)
    return m.group(1) if m else None


def parse_gpu_power(text: str) -> dict[str, float]:
    """``nvidia-smi --query-gpu=uuid,power.draw --format=csv,noheader,nounits`` -> {uuid: watts}."""
    out = {}
    for line in text.splitlines():
        parts = [p.strip() for p in line.split(",")]
        if len(parts) >= 2:
            try:
                out[parts[0]] = float(parts[1])
            except ValueError:  # "[N/A]" on cards that do not report power
                continue
    return out


def parse_gpu_apps(text: str) -> dict[str, list[str]]:
    """``nvidia-smi --query-compute-apps=gpu_uuid,pid --format=csv,noheader`` -> {uuid: [pid]}."""
    out: dict[str, list[str]] = {}
    for line in text.splitlines():
        parts = [p.strip() for p in line.split(",")]
        if len(parts) >= 2 and parts[1].isdigit():
            out.setdefault(parts[0], []).append(parts[1])
    return out


def gpu_watts_by_job(power: dict[str, float], apps: dict[str, list[str]], proc: str = "/proc") -> tuple[dict[str, float], float]:
    """Give each GPU's draw to the job(s) with processes on it. Returns (per job, unattributed)."""
    jobs: dict[str, float] = {}
    idle = 0.0
    for uuid, watts in power.items():
        owners = sorted({j for j in (job_of_pid(p, proc) for p in apps.get(uuid, [])) if j})
        if not owners:
            idle += watts
            continue
        for j in owners:
            jobs[j] = jobs.get(j, 0.0) + watts / len(owners)
    return jobs, idle


def query_gpus(nvidia_smi: str = "nvidia-smi") -> tuple[dict[str, float], dict[str, list[str]]]:
    try:
        p = subprocess.run([nvidia_smi, "--query-gpu=uuid,power.draw", "--format=csv,noheader,nounits"],
                           capture_output=True, text=True, timeout=30)
        a = subprocess.run([nvidia_smi, "--query-compute-apps=gpu_uuid,pid", "--format=csv,noheader"],
                           capture_output=True, text=True, timeout=30)
    except (OSError, subprocess.TimeoutExpired):
        return {}, {}
    if p.returncode != 0:
        return {}, {}
    return parse_gpu_power(p.stdout), parse_gpu_apps(a.stdout if a.returncode == 0 else "")


def attribute(cpu_watts: float, job_cpu_delta: dict[str, int], node_cpu_delta: int, gpu_jobs: dict[str, float],
              gpu_idle: float, overhead: float = 1.0) -> dict:
    """Split measured node power between jobs.

    CPU and memory power is divided in proportion to CPU time used. Whatever
    share belongs to system work, or to an idle node, is reported as
    ``unattributed`` rather than spread over jobs that did not cause it.
    """
    rows: dict[str, dict] = {}
    used = 0.0
    for job, delta in job_cpu_delta.items():
        share = (delta / node_cpu_delta) if node_cpu_delta > 0 else 0.0
        share = max(0.0, min(1.0, share))
        w = cpu_watts * share
        used += w
        rows[job] = {"job": job, "cpu_w": w, "gpu_w": 0.0}
    for job, w in gpu_jobs.items():
        rows.setdefault(job, {"job": job, "cpu_w": 0.0, "gpu_w": 0.0})["gpu_w"] = w
    out = []
    for r in rows.values():
        r["watts"] = (r["cpu_w"] + r["gpu_w"]) * overhead
        if r["watts"] > 0.05:
            out.append({k: (round(v, 1) if isinstance(v, float) else v) for k, v in r.items()})
    out.sort(key=lambda r: -r["watts"])
    node = (cpu_watts + sum(gpu_jobs.values()) + gpu_idle) * overhead
    return {"jobs": out, "node_w": round(node, 1),
            "unattributed_w": round(max(0.0, node - sum(r["watts"] for r in out)), 1)}


def sample(scope_path: str, cgroot: str, rapl_root: str = POWERCAP) -> dict:
    jobs, node = read_cpu_usec(scope_path, cgroot)
    return {"ts": time.time(), "rapl": read_rapl(rapl_root), "jobs": jobs, "node": node}


def step(prev: dict, cur: dict, gpus: tuple[dict, dict] | None = None, overhead: float = 1.0, proc: str = "/proc") -> dict:
    """Per-job power between two ``sample`` results."""
    seconds = cur["ts"] - prev["ts"]
    cpu_w = rapl_watts(prev["rapl"], cur["rapl"], seconds)
    deltas = {j: max(0, u - prev["jobs"].get(j, u)) for j, u in cur["jobs"].items()}
    power, apps = gpus if gpus is not None else ({}, {})
    gpu_jobs, gpu_idle = gpu_watts_by_job(power, apps, proc)
    res = attribute(cpu_w, deltas, max(0, cur["node"] - prev["node"]), gpu_jobs, gpu_idle, overhead)
    res["seconds"] = round(seconds, 1)
    return res


def write_node_power(out_dir: str, res: dict, node: str | None = None, now: float | None = None) -> str:
    node = node or socket.gethostname().split(".")[0]
    os.makedirs(out_dir, exist_ok=True)
    path = os.path.join(out_dir, f"{node}.json")
    tmp = path + ".tmp"
    with open(tmp, "w") as fh:
        json.dump({"node": node, "ts": now or time.time(), **res}, fh)
    os.replace(tmp, path)
    return path


def cluster_power(out_dir: str, max_age: float = 120, now: float | None = None) -> dict:
    """Merge node files: total kW, per-job watts across nodes, and how many nodes are reporting."""
    now = now or time.time()
    jobs: dict[str, dict] = {}
    total = unattributed = 0.0
    fresh = stale = 0
    for path in glob.glob(os.path.join(out_dir, "*.json")):
        try:
            doc = json.load(open(path))
        except (OSError, ValueError):
            continue
        if now - doc.get("ts", 0) > max_age:
            stale += 1
            continue
        fresh += 1
        total += doc.get("node_w", 0.0)
        unattributed += doc.get("unattributed_w", 0.0)
        for r in doc.get("jobs", []):
            a = jobs.setdefault(r["job"], {"job": r["job"], "watts": 0.0, "cpu_w": 0.0, "gpu_w": 0.0, "nodes": 0})
            for f in ("watts", "cpu_w", "gpu_w"):
                a[f] += r[f]
            a["nodes"] += 1
    return {"kw": total / 1000, "unattributed_kw": unattributed / 1000, "fresh": fresh, "stale": stale,
            "jobs": sorted(jobs.values(), key=lambda r: -r["watts"])}


def probe_jobpower(cfg: dict, memo: dict) -> float:
    """Governor probe: measured kW across reporting nodes.

    With ``expect_nodes`` set, the figure is scaled up for nodes that have not
    reported, so a quiet agent does not look like a power saving.
    """
    c = cluster_power(cfg["dir"], cfg.get("max_age", 120))
    if c["fresh"] < int(cfg.get("min_nodes", 1)):
        raise RuntimeError(f"only {c['fresh']} node(s) reporting in {cfg['dir']}")
    kw = c["kw"]
    expect = int(cfg.get("expect_nodes", 0))
    if expect > c["fresh"]:
        kw *= expect / c["fresh"]
    return kw
