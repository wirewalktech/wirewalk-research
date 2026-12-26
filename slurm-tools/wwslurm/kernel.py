"""User-space side of the kernel probes in ``kernel/``.

Loads the eBPF objects with ``bpftool``, tells them where Slurm's job cgroups
are, and turns their maps into things the rest of wwslurm already uses:

  per-job filesystem I/O   -> rate files the budget governor reads (``jobio`` probe)
  checkpoint-sized closes  -> ``ckpt=<time>`` marks for preempt/lostwork
  hardware fault events    -> JSON lines for ``wwslurm trust --events``
  job-first CPU scheduler  -> load, configure, report

Everything here runs on a compute node as root. Only ``bpftool`` is needed at
run time; the objects are built once with clang (see kernel/Makefile).
"""
from __future__ import annotations

import glob
import json
import os
import re
import socket
import struct
import subprocess
import time

from . import trust

PIN_ROOT = "/sys/fs/bpf/wwslurm"
BPFFS = "/sys/fs/bpf"
CGROOT = "/sys/fs/cgroup"

# Layouts from kernel/ww_common.h. tests/test_kernel.py compiles the header and
# checks these against the C compiler's view.
CFG = struct.Struct("<QIIQ")
IO_KEY = struct.Struct("<QQ")
IO_VAL = struct.Struct("<6Q")
CKPT_VAL = struct.Struct("<QQQ48s")
FAULT_EV = struct.Struct("<QIIQ104s")
FAULT_SLOTS = 256
IO_FIELDS = ("rbytes", "wbytes", "rcalls", "wcalls", "opens", "fsyncs")

FS_MAGIC = {
    "gpfs": 0x47504653, "lustre": 0x0BD00BD0, "nfs": 0x6969, "beegfs": 0x19830326, "cephfs": 0x00C36400,
    "xfs": 0x58465342, "ext4": 0xEF53, "btrfs": 0x9123683E, "tmpfs": 0x01021994, "fuse": 0x65735546,
    "overlay": 0x794C7630, "weka": 0x57656B61,
}
FS_NAME = {v: k for k, v in FS_MAGIC.items()}
DEFAULT_WATCH = ("gpfs", "lustre", "nfs", "beegfs", "cephfs", "weka")

FAULT_KINDS = {1: "ecc_corrected", 2: "ecc_uncorrected", 3: "mce_corrected", 4: "mce_uncorrected",
               5: "console", 6: "link_flap"}
FAULT_OBJECTS = ("wwfault_mc", "wwfault_mce", "wwfault_console", "wwfault_link")
IGNORE_IFACE = re.compile(r"^(lo|docker|veth|virbr|br-|cni|flannel|cali|tun|tap|kube)")
DEFAULT_CKPT_PATTERN = r"(ckpt|checkpoint|chk|restart|snapshot|\.pt$|\.pth$|\.safetensors$|\.h5$|\.hdf5$|\.npz$|\.bin$)"


class KernelError(RuntimeError):
    pass


# -- bpftool -----------------------------------------------------------------
def bpftool(*args: str, tool: str = "bpftool", check: bool = True) -> str:
    try:
        res = subprocess.run([tool, *args], capture_output=True, text=True, timeout=60)
    except FileNotFoundError:
        raise KernelError("bpftool not found; install it (package bpftool or linux-tools)") from None
    if check and res.returncode != 0:
        raise KernelError(f"bpftool {' '.join(args)}: {(res.stderr or res.stdout).strip()}")
    return res.stdout


def _bytes(v) -> bytes:
    """bpftool prints raw bytes as ["0x01", "0x00", ...]."""
    return bytes(int(x, 16) if isinstance(x, str) else int(x) for x in v)


def parse_dump(text: str) -> list[tuple[bytes, list[bytes]]]:
    """Parse ``bpftool -j map dump``: [(key, [value per CPU])]; plain maps have one value."""
    out = []
    for ent in json.loads(text or "[]"):
        if "key" not in ent:
            continue
        if "values" in ent:
            vals = [_bytes(v["value"]) for v in ent["values"]]
        else:
            vals = [_bytes(ent["value"])]
        out.append((_bytes(ent["key"]), vals))
    return out


def hexargs(data: bytes) -> list[str]:
    return [f"{b:02x}" for b in data]


def map_path(obj: str, name: str, pin_root: str = PIN_ROOT) -> str:
    return os.path.join(pin_root, obj, "maps", name)


def dump(path: str) -> list[tuple[bytes, list[bytes]]]:
    return parse_dump(bpftool("-j", "map", "dump", "pinned", path))


# -- cgroups -----------------------------------------------------------------
def find_scope(cgroot: str = CGROOT) -> tuple[str, int, int]:
    """Find the cgroup directory that holds Slurm's ``job_<id>`` cgroups.

    Returns (path, level, cgroup id). The cgroup id is the directory's inode
    number, which is what the kernel reports to eBPF programs.
    """
    if not os.path.exists(os.path.join(cgroot, "cgroup.controllers")):
        raise KernelError(f"{cgroot} is not a cgroup v2 mount; the probes need cgroup v2 "
                          "(Slurm CgroupPlugin=cgroup/v2)")
    cands = glob.glob(os.path.join(cgroot, "system.slice", "*slurmstepd.scope"))
    cands += [os.path.dirname(p) for p in glob.glob(os.path.join(cgroot, "**", "job_*"), recursive=True)
              if os.path.isdir(p)]
    for path in dict.fromkeys(cands):
        if os.path.isdir(path):
            rel = os.path.relpath(path, cgroot)
            return path, len(rel.split(os.sep)), os.stat(path).st_ino
    raise KernelError("no Slurm job cgroup scope found (is slurmd running with cgroup/v2?)")


def jobs_by_cgid(scope_path: str) -> dict[int, str]:
    out = {}
    for path in glob.glob(os.path.join(scope_path, "job_*")):
        m = re.search(r"job_(\d+)$", path)
        if m and os.path.isdir(path):
            out[os.stat(path).st_ino] = m.group(1)
    return out


# -- load / configure --------------------------------------------------------
def preflight(cgroot: str = CGROOT, tracing: str = "/sys/kernel/tracing") -> list[tuple[str, bool, str]]:
    """Checks to run on a node before loading anything: [(what, ok, detail)]."""
    out = []
    v2 = os.path.exists(os.path.join(cgroot, "cgroup.controllers"))
    out.append(("cgroup v2", v2, cgroot if v2 else "not a cgroup v2 mount; job attribution needs it"))
    btf = os.path.exists("/sys/kernel/btf/vmlinux")
    out.append(("kernel BTF", btf, "/sys/kernel/btf/vmlinux" if btf else "missing; CO-RE objects cannot load"))
    try:
        ver = bpftool("version").splitlines()[0]
        m = re.search(r"v(\d+)\.(\d+)", ver)
        new = bool(m) and (int(m.group(1)), int(m.group(2))) >= (7, 2)
        out.append(("bpftool", new, ver if new else f"{ver}: need v7.2+ for 'loadall ... autoattach'"))
    except KernelError as exc:
        out.append(("bpftool", False, str(exc)))
    try:
        scope, level, cgid = find_scope(cgroot)
        out.append(("Slurm job cgroups", True, f"{scope} (level {level}, id {cgid})"))
    except KernelError as exc:
        out.append(("Slurm job cgroups", False, str(exc)))
    ok, detail = mce_format_ok(tracing)
    out.append(("mce_record layout", ok, detail))
    for ev in ("ras/mc_event", "printk/console"):
        have = os.path.exists(os.path.join(tracing, "events", ev))
        out.append((f"tracepoint {ev}", have, "present" if have else "absent; that fault source will be skipped"))
    scx = os.path.exists("/sys/kernel/sched_ext")
    out.append(("sched_ext", scx, open("/sys/kernel/sched_ext/state").read().strip() if scx
                else "kernel built without CONFIG_SCHED_CLASS_EXT; wwsched cannot load"))
    return out


def mce_format_ok(tracing: str = "/sys/kernel/tracing") -> tuple[bool, str]:
    """wwfault_mce reads MCi_STATUS at a fixed offset; confirm it on this kernel."""
    path = os.path.join(tracing, "events", "mce", "mce_record", "format")
    if not os.path.exists(path):
        return False, "tracepoint absent (not x86, or tracefs not mounted); MCE source will be skipped"
    with open(path) as fh:
        m = re.search(r"field:u64 status;\s*offset:(\d+);", fh.read())
    if m and int(m.group(1)) == 24:
        return True, "status at offset 24"
    return False, f"status at offset {m.group(1) if m else '?'}, expected 24; MCE source will be skipped"


def load_object(obj_file: str, name: str, pin_root: str = PIN_ROOT) -> None:
    pin = os.path.join(pin_root, name)
    if os.path.exists(pin):
        raise KernelError(f"{name} is already loaded (pinned at {pin}); unload it first")
    os.makedirs(pin_root, exist_ok=True)
    bpftool("prog", "loadall", obj_file, pin, "pinmaps", os.path.join(pin, "maps"), "autoattach")


def unload(name: str, pin_root: str = PIN_ROOT) -> bool:
    """Remove the pins; the kernel detaches and frees the programs when the last pin goes."""
    import shutil

    pin = os.path.join(pin_root, name)
    if not os.path.exists(pin):
        return False
    shutil.rmtree(pin)
    return True


def write_cfg(path: str, scope_cgid: int, scope_level: int, all_fs: bool, ckpt_min_bytes: int) -> None:
    val = CFG.pack(scope_cgid, scope_level, 1 if all_fs else 0, ckpt_min_bytes)
    bpftool("map", "update", "pinned", path, "key", "hex", *hexargs(struct.pack("<I", 0)),
            "value", "hex", *hexargs(val))


def watch_filesystems(path: str, names) -> None:
    for n in names:
        magic = FS_MAGIC[n] if n in FS_MAGIC else int(n, 0)
        bpftool("map", "update", "pinned", path, "key", "hex", *hexargs(struct.pack("<Q", magic)),
                "value", "hex", "01")


def load_all(obj_dir: str, watch=DEFAULT_WATCH, all_fs: bool = False, ckpt_min_mb: int = 64,
             faults: bool = True, cgroot: str = CGROOT, log=print) -> None:
    scope, level, cgid = find_scope(cgroot)
    load_object(os.path.join(obj_dir, "wwjob.bpf.o"), "wwjob")
    write_cfg(map_path("wwjob", "ww_cfg"), cgid, level, all_fs, ckpt_min_mb << 20)
    watch_filesystems(map_path("wwjob", "ww_fs"), watch)
    log(f"wwjob loaded; jobs under {scope}; counting {'every filesystem' if all_fs else ', '.join(watch)}")
    if not faults:
        return
    mce_ok, why = mce_format_ok()
    for name in FAULT_OBJECTS:
        if name == "wwfault_mce" and not mce_ok:
            log(f"{name} skipped: {why}")
            continue
        try:
            load_object(os.path.join(obj_dir, f"{name}.bpf.o"), name)
            log(f"{name} loaded")
        except KernelError as exc:  # a missing tracepoint on this kernel is not fatal
            unload(name)
            log(f"{name} skipped: {exc}")


def unload_all(log=print) -> None:
    for name in ("wwjob",) + FAULT_OBJECTS:
        if unload(name):
            log(f"{name} unloaded")
    for m in ("ww_fault_log", "ww_fault_seq"):
        p = os.path.join(BPFFS, m)
        if os.path.exists(p):
            os.unlink(p)


# -- job I/O -----------------------------------------------------------------
def read_io(entries, jobs: dict[int, str]) -> dict[tuple[str, str], dict[str, int]]:
    """Sum per-CPU counters into {(job id, filesystem): counters}. Unknown cgroups are kept as 'cg<id>'."""
    out: dict[tuple[str, str], dict[str, int]] = {}
    for key, vals in entries:
        cgid, magic = IO_KEY.unpack(key[:IO_KEY.size])
        job = jobs.get(cgid, f"cg{cgid}")
        fs = FS_NAME.get(magic, hex(magic))
        tot = out.setdefault((job, fs), dict.fromkeys(IO_FIELDS, 0))
        for v in vals:
            for f, n in zip(IO_FIELDS, IO_VAL.unpack(v[:IO_VAL.size])):
                tot[f] += n
    return out


def io_rates(prev: dict, cur: dict, seconds: float) -> list[dict]:
    """Per-job rates between two ``read_io`` samples, busiest first."""
    rows = []
    if seconds <= 0:
        return rows
    for key, c in cur.items():
        p = prev.get(key, dict.fromkeys(IO_FIELDS, 0))
        d = {f: c[f] - p[f] for f in IO_FIELDS}
        if any(v < 0 for v in d.values()):  # counters restarted (probe reloaded)
            d = dict(c)
        if not any(d.values()):
            continue
        rows.append({"job": key[0], "fs": key[1],
                     "read_mb_s": d["rbytes"] / seconds / 1e6, "write_mb_s": d["wbytes"] / seconds / 1e6,
                     "ops_s": (d["rcalls"] + d["wcalls"]) / seconds,
                     "meta_s": (d["opens"] + d["fsyncs"]) / seconds})
    rows.sort(key=lambda r: -(r["read_mb_s"] + r["write_mb_s"] + r["meta_s"] / 1000))
    return rows


def write_node_rates(out_dir: str, rows: list[dict], node: str | None = None, now: float | None = None) -> str:
    """Publish this node's per-job rates where the governor (on another host) can read them."""
    node = node or socket.gethostname().split(".")[0]
    os.makedirs(out_dir, exist_ok=True)
    path = os.path.join(out_dir, f"{node}.json")
    tmp = path + ".tmp"
    with open(tmp, "w") as fh:
        json.dump({"node": node, "ts": now or time.time(), "jobs": rows}, fh)
    os.replace(tmp, path)
    return path


def cluster_rates(out_dir: str, max_age: float = 120, now: float | None = None) -> tuple[list[dict], int, int]:
    """Merge every node's rate file: (rows summed per job and filesystem, fresh nodes, stale nodes)."""
    now = now or time.time()
    acc: dict[tuple[str, str], dict] = {}
    fresh = stale = 0
    for path in glob.glob(os.path.join(out_dir, "*.json")):
        try:
            with open(path) as fh:
                doc = json.load(fh)
        except (OSError, ValueError):
            continue
        if now - doc.get("ts", 0) > max_age:
            stale += 1
            continue
        fresh += 1
        for r in doc.get("jobs", []):
            a = acc.setdefault((r["job"], r["fs"]), {"job": r["job"], "fs": r["fs"], "read_mb_s": 0.0,
                                                    "write_mb_s": 0.0, "ops_s": 0.0, "meta_s": 0.0, "nodes": 0})
            for f in ("read_mb_s", "write_mb_s", "ops_s", "meta_s"):
                a[f] += r[f]
            a["nodes"] += 1
    rows = sorted(acc.values(), key=lambda r: -(r["read_mb_s"] + r["write_mb_s"]))
    return rows, fresh, stale


def probe_jobio(cfg: dict, memo: dict) -> float:
    """Governor probe: measured load on one filesystem, summed over all jobs and nodes.

    ``metric`` is ``mb_s`` (read+write, default), ``ops_s`` or ``meta_s``.
    Raises when no node has reported recently, so the governor holds position.
    """
    rows, fresh, _ = cluster_rates(cfg["dir"], cfg.get("max_age", 120))
    if fresh < int(cfg.get("min_nodes", 1)):
        raise RuntimeError(f"only {fresh} node(s) reporting in {cfg['dir']}")
    metric = cfg.get("metric", "mb_s")
    total = 0.0
    for r in rows:
        if cfg.get("filesystem") and r["fs"] != cfg["filesystem"]:
            continue
        total += r["read_mb_s"] + r["write_mb_s"] if metric == "mb_s" else r[metric]
    return total


# -- checkpoints -------------------------------------------------------------
def mono_to_epoch(mono_ns: int, now_wall: float | None = None, now_mono: float | None = None) -> float:
    now_wall = time.time() if now_wall is None else now_wall
    now_mono = time.monotonic() if now_mono is None else now_mono
    return now_wall - (now_mono - mono_ns / 1e9)


def read_ckpts(entries, jobs: dict[int, str], now_wall: float | None = None,
               now_mono: float | None = None) -> dict[str, dict]:
    out = {}
    for key, vals in entries:
        (cgid,) = struct.unpack("<Q", key[:8])
        if cgid not in jobs:
            continue
        mono, nbytes, count, name = CKPT_VAL.unpack(vals[0][:CKPT_VAL.size])
        out[jobs[cgid]] = {"ts": mono_to_epoch(mono, now_wall, now_mono), "bytes": nbytes, "count": count,
                           "name": name.split(b"\0", 1)[0].decode(errors="replace")}
    return out


def new_ckpts(ckpts: dict[str, dict], marked: dict[str, int], pattern: str | None = DEFAULT_CKPT_PATTERN) -> list[tuple[str, int]]:
    """Checkpoints not yet reported to Slurm: [(job id, epoch)]. ``marked`` is updated.

    A close only counts when the file name looks like a checkpoint; pass
    ``pattern=None`` to accept any large file.
    """
    rx = re.compile(pattern, re.I) if pattern else None
    out = []
    for job, c in ckpts.items():
        if marked.get(job) == c["count"]:
            continue
        marked[job] = c["count"]
        if rx and not rx.search(c["name"]):
            continue
        out.append((job, int(c["ts"])))
    return out


def mark_checkpoint(job: str, epoch: int, scontrol: str = "scontrol") -> int:
    """Write ``ckpt=<epoch>`` into the job's comment, keeping the rest of it."""
    res = subprocess.run([scontrol, "show", "job", str(job), "--json"], capture_output=True, text=True)
    comment = ""
    if res.returncode == 0:
        try:
            comment = json.loads(res.stdout)["jobs"][0].get("comment") or ""
        except (ValueError, KeyError, IndexError):
            comment = ""
    comment = re.sub(r"\s*ckpt=\d+", "", comment).strip()
    new = (comment + " " if comment else "") + f"ckpt={int(epoch)}"
    res = subprocess.run([scontrol, "update", f"JobId={job}", f"Comment={new}"], capture_output=True, text=True)
    return res.returncode


# -- faults ------------------------------------------------------------------
def read_faults(seq_entries, log_entries, last_seq: int, node: str, now_wall: float | None = None,
                now_mono: float | None = None) -> tuple[list[dict], int, int]:
    """New fault events since ``last_seq``: (trust events, new seq, events lost to wrap-around)."""
    seq = struct.unpack("<Q", seq_entries[0][1][0][:8])[0] if seq_entries else 0
    if seq < last_seq:  # probe was reloaded
        last_seq = 0
    lost = max(0, seq - last_seq - FAULT_SLOTS)
    slots = {struct.unpack("<I", k[:4])[0]: v[0] for k, v in log_entries}
    out = []
    for n in range(max(last_seq, seq - FAULT_SLOTS), seq):
        raw = slots.get(n % FAULT_SLOTS)
        if raw is None:
            continue
        mono, kind, cpu, arg, text = FAULT_EV.unpack(raw[:FAULT_EV.size])
        text = text.split(b"\0", 1)[0].decode(errors="replace").strip()
        name = FAULT_KINDS.get(kind)
        if name == "console":
            name = trust.classify_log_line(text)
        elif name == "link_flap" and IGNORE_IFACE.match(text):
            name = None
        if not name:
            continue
        out.append({"ts": round(mono_to_epoch(mono, now_wall, now_mono), 3), "node": node, "kind": name,
                    "detail": text or f"cpu {cpu} arg {arg:#x}", "seq": n})
    return out, seq, lost


def dedup_faults(events: list[dict], recent: dict, window: float = 60.0) -> list[dict]:
    """Collapse repeats of the same fault on the same device within ``window`` seconds."""
    out = []
    for e in events:
        key = (e["kind"], e["detail"] if e["kind"] == "link_flap" else "")
        if e["kind"] == "link_flap" and e["ts"] - recent.get(key, -1e18) < window:
            continue
        recent[key] = e["ts"]
        out.append(e)
    return out


# -- scheduler ---------------------------------------------------------------
SCHED_STATS = ("job_enqueues", "system_enqueues", "preempt_kicks", "guard_serves")


def sched_state() -> dict:
    base = "/sys/kernel/sched_ext"
    if not os.path.exists(base):
        return {"supported": False}
    rd = lambda p: open(p).read().strip() if os.path.exists(p) else ""
    return {"supported": True, "state": rd(f"{base}/state"), "ops": rd(f"{base}/root/ops"),
            "enable_seq": rd(f"{base}/enable_seq")}


def sched_load(obj_file: str, cgroot: str = CGROOT, pin_root: str = PIN_ROOT) -> None:
    st = sched_state()
    if not st["supported"]:
        raise KernelError("this kernel has no sched_ext (CONFIG_SCHED_CLASS_EXT, 6.12 or later)")
    if st["state"] == "enabled":
        raise KernelError(f"a sched_ext scheduler is already running: {st['ops']}")
    scope, level, cgid = find_scope(cgroot)
    os.makedirs(pin_root, exist_ok=True)
    bpftool("struct_ops", "register", obj_file, os.path.join(pin_root, "sched"))
    val = CFG.pack(cgid, level, 0, 0)
    bpftool("map", "update", "name", "ww_sched_cfg", "key", "hex", *hexargs(struct.pack("<I", 0)),
            "value", "hex", *hexargs(val))


def sched_unload(pin_root: str = PIN_ROOT) -> bool:
    return unload("sched", pin_root)


def read_sched_stats(entries) -> dict[str, int]:
    out = dict.fromkeys(SCHED_STATS, 0)
    for key, vals in entries:
        idx = struct.unpack("<I", key[:4])[0]
        if idx < len(SCHED_STATS):
            out[SCHED_STATS[idx]] = sum(struct.unpack("<Q", v[:8])[0] for v in vals)
    return out


# -- node agent --------------------------------------------------------------
def agent_step(state: dict, io_dir: str | None, faults_file: str | None, mark: bool,
               pattern: str | None = DEFAULT_CKPT_PATTERN, cgroot: str = CGROOT, log=print) -> dict:
    """One pass of the node agent. ``state`` carries memory between passes."""
    now = time.time()
    scope = state.get("scope") or find_scope(cgroot)[0]
    state["scope"] = scope
    jobs = jobs_by_cgid(scope)
    result = {"jobs": len(jobs), "rates": [], "marked": [], "faults": []}

    cur = read_io(dump(map_path("wwjob", "ww_io")), jobs)
    if "io" in state:
        result["rates"] = io_rates(state["io"], cur, now - state["io_ts"])
        if io_dir:
            write_node_rates(io_dir, result["rates"], now=now)
    state["io"], state["io_ts"] = cur, now

    if mark:
        ck = read_ckpts(dump(map_path("wwjob", "ww_ckpt")), jobs)
        for job, epoch in new_ckpts(ck, state.setdefault("marked", {}), pattern):
            rc = mark_checkpoint(job, epoch)
            result["marked"].append((job, epoch, rc))
            log(f"job {job}: checkpoint at {epoch} ({ck[job]['name']}, {ck[job]['bytes'] >> 20} MB)"
                + ("" if rc == 0 else " - scontrol update failed"))

    seq_path = os.path.join(BPFFS, "ww_fault_seq")
    if faults_file and os.path.exists(seq_path):
        seq_file = faults_file + ".seq"  # survives agent restarts, so events are not written twice
        if "fault_seq" not in state and os.path.exists(seq_file):
            try:
                state["fault_seq"] = int(open(seq_file).read().split()[0])
            except (ValueError, IndexError):
                pass
        events, seq, lost = read_faults(dump(seq_path), dump(os.path.join(BPFFS, "ww_fault_log")),
                                        state.get("fault_seq", 0), socket.gethostname().split(".")[0])
        if seq != state.get("fault_seq"):
            os.makedirs(os.path.dirname(os.path.abspath(seq_file)), exist_ok=True)
            with open(seq_file, "w") as fh:
                fh.write(f"{seq}\n")
        state["fault_seq"] = seq
        events = dedup_faults(events, state.setdefault("fault_recent", {}))
        if lost:
            log(f"{lost} fault event(s) overwritten before they were read; poll more often")
        if events:
            os.makedirs(os.path.dirname(os.path.abspath(faults_file)), exist_ok=True)
            with open(faults_file, "a") as fh:
                for e in events:
                    fh.write(json.dumps(e) + "\n")
            result["faults"] = events
    return result
