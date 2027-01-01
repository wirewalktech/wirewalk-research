"""Budget governor: make storage load and site power schedulable.

Slurm already knows how to make jobs wait for a counted resource: licenses.
The governor turns a live measurement into a number of license tokens that
may be in use, and withholds the rest with a license-only reservation that it
grows and shrinks. Jobs that carry the license queue up when the budget is
tight and flow again when it loosens. Nothing is killed and no scheduler code
changes.

  slurm.conf:   Licenses=io_gpfs0:100,power_kw:800
  job side:     plugins/job_submit/job_submit.lua attaches tokens to jobs
  this module:  probe -> allowed tokens -> reservation wwgov_<license>
"""
from __future__ import annotations

import csv
import json
import os
import re
import subprocess
import time
from datetime import datetime

RESV_PREFIX = "wwgov_"


# -- probes ------------------------------------------------------------------
def probe_latency(cfg: dict, memo: dict) -> float:
    """Milliseconds to create, write, fsync, stat and remove a small file."""
    d = cfg["path"]
    os.makedirs(d, exist_ok=True)
    size = int(cfg.get("bytes", 1 << 20))
    best = None
    for i in range(int(cfg.get("repeat", 3))):
        p = os.path.join(d, f".wwgov-probe-{os.getpid()}-{i}")
        t0 = time.perf_counter()
        fd = os.open(p, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        try:
            os.write(fd, b"\0" * size)
            os.fsync(fd)
        finally:
            os.close(fd)
        os.stat(p)
        os.unlink(p)
        ms = (time.perf_counter() - t0) * 1000
        best = ms if best is None else min(best, ms)
    return best or 0.0


def probe_command(cfg: dict, memo: dict) -> float:
    """Run a command and take the first number it prints."""
    res = subprocess.run(cfg["command"], shell=isinstance(cfg["command"], str), capture_output=True,
                         text=True, timeout=cfg.get("timeout", 30))
    m = re.search(r"-?\d+(?:\.\d+)?", res.stdout)
    if res.returncode != 0 or not m:
        raise RuntimeError(f"probe command failed: {res.stderr.strip() or res.stdout.strip()}")
    return float(m.group(0))


def probe_file(cfg: dict, memo: dict) -> float:
    with open(cfg["file"]) as fh:
        return float(fh.read().split()[0])


def parse_mmpmon_fs_io_s(text: str) -> dict[str, dict[str, float]]:
    """Parse ``mmpmon -p`` output for the ``fs_io_s`` request.

    Lines look like ``_fs_io_s_ _n_ 10.0.0.1 _nn_ node1 _rc_ 0 _t_ 1700000000
    _tu_ 123 _cl_ c1 _fs_ gpfs0 _d_ 4 _br_ 123 _bw_ 456 _oc_ 1 _cc_ 1 _rdc_ 2
    _wc_ 3 _dir_ 0 _iu_ 0``. Returns counters per filesystem.
    """
    out: dict[str, dict[str, float]] = {}
    for line in text.splitlines():
        if not line.startswith("_fs_io_s_"):
            continue
        tok = line.split()
        kv = {tok[i].strip("_"): tok[i + 1] for i in range(1, len(tok) - 1, 2)}
        fs = kv.get("fs")
        if not fs:
            continue
        out[fs] = {"t": float(kv.get("t", 0)) + float(kv.get("tu", 0)) / 1e6,
                   "br": float(kv.get("br", 0)), "bw": float(kv.get("bw", 0)),
                   "rdc": float(kv.get("rdc", 0)), "wc": float(kv.get("wc", 0))}
    return out


def probe_mmpmon(cfg: dict, memo: dict) -> float:
    """MB/s (read+write) on one GPFS filesystem as seen from this node, between two polls."""
    cmd = cfg.get("command") or "echo fs_io_s | /usr/lpp/mmfs/bin/mmpmon -p -s"
    res = subprocess.run(cmd, shell=True, capture_output=True, text=True, timeout=cfg.get("timeout", 30))
    cur = parse_mmpmon_fs_io_s(res.stdout).get(cfg["filesystem"])
    if cur is None:
        raise RuntimeError(f"mmpmon reported nothing for {cfg['filesystem']}")
    prev = memo.get("mmpmon")
    memo["mmpmon"] = cur
    if not prev or cur["t"] <= prev["t"]:
        return 0.0
    return ((cur["br"] - prev["br"]) + (cur["bw"] - prev["bw"])) / (cur["t"] - prev["t"]) / 1e6


def probe_schedule(cfg: dict, memo: dict, now: float | None = None) -> float:
    """Look up the current value in an hourly table.

    CSV with a header; columns ``day`` (mon..sun, or ``*``), ``hour`` (0-23 or
    ``a-b``) and ``value``. Later rows win, so put the general rule first.
    """
    dt = datetime.fromtimestamp(now or time.time())
    day = dt.strftime("%a").lower()
    val = float(cfg.get("default", 0))
    with open(cfg["file"]) as fh:
        for row in csv.DictReader(fh):
            d = (row.get("day") or "*").strip().lower()
            if d not in ("*", day) and day not in [x.strip() for x in d.split("|")]:
                continue
            h = (row.get("hour") or "*").strip()
            if h != "*":
                lo, _, hi = h.partition("-")
                if not (int(lo) <= dt.hour <= int(hi or lo)):
                    continue
            val = float(row["value"])
    return val


def probe_fixed(cfg: dict, memo: dict) -> float:
    return float(cfg["value"])


def probe_jobio(cfg: dict, memo: dict) -> float:
    """Measured per-job filesystem load from the kernel probe, summed across nodes."""
    from .kernel import probe_jobio as _probe

    return _probe(cfg, memo)


def probe_jobpower(cfg: dict, memo: dict) -> float:
    """Measured kW from the node agents' RAPL and GPU readings."""
    from .energy import probe_jobpower as _probe

    return _probe(cfg, memo)


PROBES = {"jobio": probe_jobio, "jobpower": probe_jobpower, "latency": probe_latency, "command": probe_command, "file": probe_file,
          "mmpmon": probe_mmpmon, "schedule": probe_schedule, "fixed": probe_fixed}


# -- policy ------------------------------------------------------------------
def allowed_for(value: float, budget: dict) -> int:
    """Map a probe value to allowed tokens.

    ``levels`` is a list of ``{"above": x, "allow": n}``; the highest ``above``
    not exceeding the value wins. With ``"direct": true`` the probe value is the
    allowance itself (used for power caps read from a schedule).
    """
    total = int(budget["total"])
    if budget.get("direct"):
        return max(0, min(total, int(value)))
    allow = total
    for lvl in sorted(budget.get("levels", []), key=lambda l: l["above"]):
        if value >= lvl["above"]:
            allow = int(lvl["allow"])
    return max(0, min(total, allow))


def step(budget: dict, value: float, memo: dict) -> dict:
    """One control step. Tightening is immediate; loosening waits for ``calm`` good samples in a row."""
    want = allowed_for(value, budget)
    cur = memo.get("allowed", int(budget["total"]))
    calm = int(budget.get("calm", 3))
    if want < cur:
        memo["streak"] = 0
        new = want
    elif want > cur:
        memo["streak"] = memo.get("streak", 0) + 1
        if memo["streak"] >= calm:
            ramp = budget.get("ramp")
            new = min(want, cur + int(ramp)) if ramp else want
            memo["streak"] = 0
        else:
            new = cur
    else:
        memo["streak"] = 0
        new = cur
    memo["allowed"] = new
    return {"budget": budget["name"], "license": budget["license"], "value": value, "want": want,
            "allowed": new, "withhold": int(budget["total"]) - new}


# -- actuation ---------------------------------------------------------------
def reservation_commands(license: str, withhold: int, exists: bool, user: str = "root") -> list[list[str]]:
    name = RESV_PREFIX + license
    if withhold <= 0:
        return [["scontrol", "delete", f"ReservationName={name}"]] if exists else []
    if exists:
        return [["scontrol", "update", f"ReservationName={name}", f"Licenses={license}:{withhold}"]]
    return [["scontrol", "create", "reservation", f"ReservationName={name}", "StartTime=now",
             "Duration=UNLIMITED", f"Users={user}", "Flags=LICENSE_ONLY", f"Licenses={license}:{withhold}"]]


def current_withhold(license: str, scontrol: str = "scontrol") -> int | None:
    """Tokens the governor's reservation holds now, or None if there is no reservation."""
    res = subprocess.run([scontrol, "show", "reservation", RESV_PREFIX + license, "-o"],
                         capture_output=True, text=True)
    if res.returncode != 0 or "ReservationName=" not in res.stdout:
        return None
    m = re.search(rf"Licenses={re.escape(license)}:(\d+)", res.stdout)
    return int(m.group(1)) if m else 0


def load_config(path: str) -> dict:
    with open(path) as fh:
        return json.load(fh)


def run_once(cfg: dict, memos: dict, apply: bool = False, scontrol: str = "scontrol", log=print) -> list[dict]:
    out = []
    for b in cfg["budgets"]:
        memo = memos.setdefault(b["name"], {})
        try:
            value = PROBES[b["probe"]["type"]](b["probe"], memo)
        except Exception as exc:  # a broken probe must not open or close the gate by accident
            fail = b.get("on_probe_error", "hold")
            log(f"{b['name']}: probe failed ({exc}); policy={fail}")
            if fail == "hold":
                continue
            value = float(b.get("error_value", 0))
        have = current_withhold(b["license"], scontrol) if apply else memo.get("withheld")
        if "allowed" not in memo and have:
            memo["allowed"] = int(b["total"]) - have  # pick up where the last run left off
        dec = step(b, value, memo)
        cmds = []
        if have != dec["withhold"] and not (have is None and dec["withhold"] == 0):
            cmds = reservation_commands(b["license"], dec["withhold"], have is not None,
                                        cfg.get("reservation_user", "root"))
        dec["commands"] = [" ".join(c) for c in cmds]
        if apply:
            for c in cmds:
                c[0] = scontrol
                res = subprocess.run(c, capture_output=True, text=True)
                if res.returncode != 0:
                    dec["error"] = (res.stderr or res.stdout).strip()
                    log(f"{b['name']}: {' '.join(c)} failed: {dec['error']}")
        else:
            memo["withheld"] = dec["withhold"] if dec["withhold"] > 0 else None
        log(f"{b['name']}: value={value:.1f} allowed={dec['allowed']}/{b['total']} withhold={dec['withhold']}"
            + (f" -> {'; '.join(dec['commands'])}" if cmds else ""))
        out.append(dec)
    return out


def run_forever(cfg: dict, apply: bool, scontrol: str = "scontrol") -> None:
    memos: dict = {}
    interval = int(cfg.get("interval", 30))
    while True:
        run_once(cfg, memos, apply, scontrol)
        time.sleep(interval)
