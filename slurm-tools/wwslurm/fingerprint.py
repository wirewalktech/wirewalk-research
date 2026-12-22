"""Job fingerprints: recognise a job you have run before and size it from history.

A fingerprint is a hash of the batch script with resource directives, comments
and blank lines removed. The *exact* fingerprint matches the same script; the
*loose* one also replaces numbers, so a parameter sweep shares one history.
History comes from ``sacct``. Advice is only given when there is enough of it.
"""
from __future__ import annotations

import hashlib
import math
import os
import re
import sqlite3
import subprocess

from .util import parse_duration

SCHEMA = """
CREATE TABLE IF NOT EXISTS runs (
  job_id TEXT PRIMARY KEY, fp TEXT, fp_loose TEXT, user TEXT, name TEXT, state TEXT,
  elapsed INTEGER, timelimit INTEGER, req_mem_mb REAL, max_rss_mb REAL, req_cpus INTEGER,
  cpu_seconds REAL, nodes INTEGER, exit_code TEXT, end_ts TEXT
);
CREATE INDEX IF NOT EXISTS runs_fp ON runs(fp);
CREATE INDEX IF NOT EXISTS runs_fpl ON runs(fp_loose);
"""
SACCT_FIELDS = ("JobID,JobName,User,State,ElapsedRaw,TimelimitRaw,ReqMem,MaxRSS,ReqCPUS,"
                "TotalCPU,NNodes,ExitCode,End")
MIN_RUNS = 3


def normalise_script(text: str) -> str:
    lines = []
    for line in text.splitlines():
        s = line.strip()
        if not s or s.startswith("#"):
            continue  # drops #SBATCH directives, the shebang and comments
        lines.append(re.sub(r"\s+", " ", s))
    return "\n".join(lines)


def fingerprints(script_text: str, user: str = "") -> tuple[str, str]:
    body = normalise_script(script_text)
    loose = re.sub(r"\d+(?:\.\d+)?", "N", body)
    h = lambda s: hashlib.sha256((user + "\0" + s).encode()).hexdigest()[:16]
    return h(body), h(loose)


def fallback_fingerprints(user: str, name: str) -> tuple[str, str]:
    """When no script is stored: user plus job name (loose: digits folded)."""
    h = lambda s: "n" + hashlib.sha256((user + "\0" + s).encode()).hexdigest()[:15]
    return h(name), h(re.sub(r"\d+", "N", name))


def _mem_mb(v: str, cpus: int = 1, nodes: int = 1) -> float:
    m = re.match(r"^([\d.]+)([KMGTP]?)([cn]?)$", (v or "").strip())
    if not m:
        return 0.0
    n = float(m.group(1)) * {"": 1 / 1024, "K": 1 / 1024, "M": 1, "G": 1024, "T": 1024 ** 2, "P": 1024 ** 3}[m.group(2)]
    if m.group(3) == "c":
        n *= cpus
    elif m.group(3) == "n":
        n *= nodes
    return n


def _cpu_seconds(v: str) -> float:
    v = (v or "").strip()
    if not v:
        return 0.0
    days = 0
    if "-" in v:
        d, v = v.split("-", 1)
        days = int(d)
    parts = [float(x) for x in v.split(":")]
    while len(parts) < 3:
        parts.insert(0, 0.0)
    return days * 86400 + parts[0] * 3600 + parts[1] * 60 + parts[2]


def parse_sacct(text: str) -> list[dict]:
    """Fold ``sacct -P -n --format=SACCT_FIELDS`` rows (job + steps) into one record per job."""
    jobs: dict[str, dict] = {}
    for line in text.splitlines():
        f = line.split("|")
        if len(f) < 13:
            continue
        full_id = f[0]
        jid = full_id.split(".")[0]
        j = jobs.setdefault(jid, {"job_id": jid, "max_rss_mb": 0.0})
        j["max_rss_mb"] = max(j["max_rss_mb"], _mem_mb(f[7] or "0"))
        if "." in full_id:
            continue
        cpus = int(f[8] or 1)
        nodes = int(f[10] or 1)
        j.update({
            "name": f[1], "user": f[2], "state": f[3].split()[0] if f[3] else "",
            "elapsed": int(f[4] or 0),
            "timelimit": int(f[5]) * 60 if f[5].isdigit() else 0,
            "req_mem_mb": _mem_mb(f[6], cpus, nodes), "req_cpus": cpus,
            "cpu_seconds": _cpu_seconds(f[9]), "nodes": nodes, "exit_code": f[11], "end_ts": f[12],
        })
    return [j for j in jobs.values() if "state" in j]


class History:
    def __init__(self, path: str):
        if path != ":memory:":
            os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
        self.db = sqlite3.connect(path)
        self.db.executescript(SCHEMA)

    def add(self, run: dict, script_text: str | None = None) -> None:
        if script_text:
            fp, fpl = fingerprints(script_text, run.get("user", ""))
        else:
            fp, fpl = fallback_fingerprints(run.get("user", ""), run.get("name", ""))
        self.db.execute(
            "INSERT OR REPLACE INTO runs VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (run["job_id"], fp, fpl, run.get("user"), run.get("name"), run.get("state"), run.get("elapsed"),
             run.get("timelimit"), run.get("req_mem_mb"), run.get("max_rss_mb"), run.get("req_cpus"),
             run.get("cpu_seconds"), run.get("nodes"), run.get("exit_code"), run.get("end_ts")))
        self.db.commit()

    def lookup(self, fp: str, fpl: str) -> tuple[str, list[dict]]:
        cols = [c[1] for c in self.db.execute("PRAGMA table_info(runs)")]
        for label, col, key in (("exact", "fp", fp), ("similar", "fp_loose", fpl)):
            rows = self.db.execute(f"SELECT * FROM runs WHERE {col}=? ORDER BY end_ts DESC LIMIT 200", (key,)).fetchall()
            if rows:
                return label, [dict(zip(cols, r)) for r in rows]
        return "none", []


def ingest(history: History, since: str = "now-7days", scripts_dir: str | None = None,
           sacct: str = "sacct", fetch_scripts: bool = True) -> int:
    res = subprocess.run([sacct, "-a", "-P", "-n", "-S", since, "--state=CD,F,TO,OOM,NF,CA,DL",
                          f"--format={SACCT_FIELDS}"], capture_output=True, text=True)
    if res.returncode != 0:
        raise RuntimeError(res.stderr.strip())
    n = 0
    for run in parse_sacct(res.stdout):
        script = None
        if scripts_dir and os.path.exists(os.path.join(scripts_dir, run["job_id"])):
            with open(os.path.join(scripts_dir, run["job_id"])) as fh:
                script = fh.read()
        elif fetch_scripts:
            r = subprocess.run([sacct, "-B", "-n", "-j", run["job_id"]], capture_output=True, text=True)
            if r.returncode == 0 and r.stdout.strip() and "NONE" not in r.stdout[:40]:
                script = "\n".join(r.stdout.splitlines()[2:]) if r.stdout.startswith("Batch Script") else r.stdout
        history.add(run, script)
        n += 1
    return n


def _pct(values: list[float], q: float) -> float:
    v = sorted(values)
    if not v:
        return 0.0
    k = (len(v) - 1) * q
    lo, hi = math.floor(k), math.ceil(k)
    return v[lo] + (v[hi] - v[lo]) * (k - lo)


def _round_up(sec: float, step: int = 300) -> int:
    return int(math.ceil(sec / step) * step)


def fmt_sbatch_time(sec: int) -> str:
    d, rem = divmod(int(sec), 86400)
    h, rem = divmod(rem, 3600)
    m, s = divmod(rem, 60)
    return f"{d}-{h:02d}:{m:02d}:{s:02d}" if d else f"{h:02d}:{m:02d}:{s:02d}"


def requested(script_text: str) -> dict:
    """Read --time and --mem from #SBATCH lines."""
    out = {}
    for line in script_text.splitlines():
        m = re.match(r"^\s*#SBATCH\s+(?:--time[= ]|-t\s*)(\S+)", line)
        if m:
            out["time"] = parse_duration(m.group(1))
        m = re.match(r"^\s*#SBATCH\s+--mem[= ](\S+)", line)
        if m:
            out["mem_mb"] = _mem_mb(m.group(1).rstrip("B") if m.group(1)[-1:].isalpha() else m.group(1) + "M")
    return out


def advise(runs: list[dict], match: str, req: dict | None = None) -> dict:
    """Turn a run history into warnings and suggested requests."""
    req = req or {}
    out = {"match": match, "runs": len(runs), "warnings": [], "suggest": {}, "lines": []}
    if not runs:
        out["lines"].append("No history for this job yet.")
        return out
    done = [r for r in runs if r["state"] == "COMPLETED"]
    by_state: dict[str, list] = {}
    for r in runs:
        by_state.setdefault(r["state"], []).append(r)
    out["lines"].append(f"{len(runs)} earlier run(s) ({match} match): " +
                        ", ".join(f"{len(v)} {k}" for k, v in sorted(by_state.items())))
    recent = runs[:5]
    for state, label in (("OUT_OF_MEMORY", "ran out of memory"), ("TIMEOUT", "hit the time limit"),
                         ("NODE_FAIL", "lost a node"), ("FAILED", "failed")):
        bad = [r for r in recent if r["state"] == state]
        if len(bad) >= 2 or (bad and recent[0]["state"] == state):
            med = _pct([r["elapsed"] for r in bad], 0.5)
            w = f"{len(bad)} of the last {len(recent)} runs {label}, typically {int(med // 60)} min in."
            if state == "OUT_OF_MEMORY":
                peak = max(r["req_mem_mb"] or 0 for r in bad)
                w += f" The largest memory request that still failed was {int(peak)} MB."
            out["warnings"].append(w)
    if len(done) >= MIN_RUNS:
        p95 = _pct([r["elapsed"] for r in done], 0.95)
        t = _round_up(max(p95 * 1.25, p95 + 300))
        out["suggest"]["time"] = t
        line = f"Completed runs took up to {fmt_sbatch_time(int(max(r['elapsed'] for r in done)))} " \
               f"(95th percentile {fmt_sbatch_time(int(p95))}). Suggested --time={fmt_sbatch_time(t)}"
        if req.get("time"):
            line += f" (you asked for {fmt_sbatch_time(req['time'])})"
            if req["time"] < p95:
                out["warnings"].append("The requested time is shorter than most completed runs needed.")
        out["lines"].append(line + ".")
        rss = [r["max_rss_mb"] for r in done if r["max_rss_mb"]]
        if len(rss) >= MIN_RUNS:
            peak = max(rss)
            mem = int(math.ceil(peak * 1.2 / 256) * 256)
            oom_floor = max([r["req_mem_mb"] or 0 for r in runs if r["state"] == "OUT_OF_MEMORY"] or [0])
            if mem <= oom_floor:
                mem = int(math.ceil(oom_floor * 1.25 / 256) * 256)
            out["suggest"]["mem_mb"] = mem
            line = f"Peak memory across completed runs was {int(peak)} MB. Suggested --mem={mem}M"
            if req.get("mem_mb"):
                line += f" (you asked for {int(req['mem_mb'])}M)"
            out["lines"].append(line + ".")
        cpu = [r["cpu_seconds"] / (r["elapsed"] * r["req_cpus"]) for r in done
               if r["elapsed"] and r["req_cpus"] and r["cpu_seconds"]]
        if cpu and _pct(cpu, 0.5) < 0.5:
            out["warnings"].append(f"Completed runs used about {int(_pct(cpu, 0.5) * 100)}% of the CPUs they asked for.")
    else:
        out["lines"].append(f"Only {len(done)} completed run(s); need {MIN_RUNS} before suggesting time or memory.")
    return out


def shrink_commands(running: list[dict], history: History, scripts: dict[str, str] | None = None,
                    min_saving: float = 0.3) -> list[dict]:
    """Propose lower memory for running jobs whose history shows they never use what they hold.

    Uses the running-job memory update added in Slurm 26.05
    (``scontrol update job=<id> MinMemoryNode=<MB>``).
    """
    out = []
    for job in running:
        script = (scripts or {}).get(str(job["id"]))
        fp, fpl = fingerprints(script, job["user"]) if script else fallback_fingerprints(job["user"], job["name"])
        match, runs = history.lookup(fp, fpl)
        done = [r for r in runs if r["state"] == "COMPLETED" and r["max_rss_mb"]]
        if len(done) < 5 or any(r["state"] == "OUT_OF_MEMORY" for r in runs[:10]):
            continue
        per_node_have = job["mem_mb"] / max(1, job["nodes"])
        per_node_need = max(r["max_rss_mb"] / max(1, r["nodes"] or 1) for r in done) * 1.25
        target = int(math.ceil(per_node_need / 256) * 256)
        if per_node_have and target < per_node_have * (1 - min_saving):
            out.append({"id": job["id"], "from_mb": int(per_node_have), "to_mb": target, "runs": len(done),
                        "command": ["scontrol", "update", f"job={job['id']}", f"MinMemoryNode={target}"]})
    return out
