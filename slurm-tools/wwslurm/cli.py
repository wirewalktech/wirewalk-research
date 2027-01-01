"""Command line for the Wirewalk Slurm tools. Run ``wwslurm --help``."""
from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import time

from . import __version__, energy, fingerprint, governor, kernel, tide, trust
from .collect import collect_live, load_snapshot, save_snapshot
from .explain import explain
from .planner import INF, apply_scenario, compare, plan
from .store import Store, default_path
from .util import compress_hostlist, expand_hostlist, fmt_dur, fmt_time, parse_when


def _state(args, need_store: bool = False) -> dict:
    """Pick the state source: --snapshot file, --at time from the store, or the live controller."""
    if getattr(args, "snapshot", None):
        return load_snapshot(args.snapshot)
    if getattr(args, "at", None) or need_store:
        store = Store(args.db)
        st = store.state_at(parse_when(args.at) if args.at else None)
        if st.get("sample_ts") is None:
            sys.exit(f"No recorded data at that time in {args.db}.")
        if args.at:
            st["ts"] = parse_when(args.at)
        return st
    return collect_live()


def cmd_record(args) -> int:
    store = Store(args.db)
    n = 0
    while True:
        t0 = time.time()
        try:
            changes = store.record(collect_live())
            if args.verbose:
                print(f"{fmt_time(t0)} {changes} change(s)", flush=True)
        except Exception as exc:  # the controller may be restarting; keep recording
            print(f"{fmt_time(t0)} collect failed: {exc}", file=sys.stderr, flush=True)
        n += 1
        if args.once or (args.count and n >= args.count):
            return 0
        if args.keep_days and n % 240 == 0:
            store.prune(time.time() - args.keep_days * 86400)
        time.sleep(max(0.0, args.interval - (time.time() - t0)))


def cmd_snapshot(args) -> int:
    st = _state(args)
    if args.out:
        save_snapshot(st, args.out)
        print(f"Wrote {args.out}: {len(st['jobs'])} job(s), {len(st['nodes'])} node(s).")
    else:
        json.dump(st, sys.stdout, indent=1, sort_keys=True)
    return 0


def cmd_replay(args) -> int:
    store = Store(args.db)
    first, last, samples = store.span()
    if not samples:
        sys.exit(f"{args.db} holds no samples yet. Start `wwslurm record`.")
    if args.events:
        since = parse_when(args.since) if args.since else first
        until = parse_when(args.at) if args.at else last
        for ts, kind, eid, field, old, new in store.events(since, until):
            if args.kind and kind != args.kind:
                continue
            print(f"{fmt_time(ts)}  {kind[:-1]:<11} {eid:<12} {field}: {old} -> {new}")
        return 0
    ts = parse_when(args.at) if args.at else last
    st = store.state_at(ts)
    if args.json:
        json.dump(st, sys.stdout, indent=1, sort_keys=True)
        return 0
    print(f"Cluster state at {fmt_time(ts)} (recorded {fmt_time(first)} to {fmt_time(last)}, {samples} samples)")
    by_state: dict[str, list[str]] = {}
    for n in st["nodes"].values():
        by_state.setdefault("+".join([n["state"]] + n["state_flags"]), []).append(n["name"])
    print("\nNodes")
    for s, names in sorted(by_state.items()):
        print(f"  {s:<22} {len(names):>4}  {compress_hostlist(names)}")
    print("\nJobs")
    print(f"  {'JOBID':<10}{'USER':<10}{'PART':<8}{'STATE':<11}{'REASON':<22}{'N':>3}{'GPU':>4}  NODES/START")
    jobs = sorted(st["jobs"].values(), key=lambda j: (j["state"] != "RUNNING", -j["priority"], j["id"]))
    for j in jobs[: args.limit]:
        where = compress_hostlist(j["node_list"]) if j["node_list"] else ""
        print(f"  {str(j['id']):<10}{j['user'][:9]:<10}{j['partition'][:7]:<8}{j['state'][:10]:<11}"
              f"{j['reason'][:21]:<22}{j['nodes']:>3}{j['gpus']:>4}  {where}")
    if len(jobs) > args.limit:
        print(f"  ... {len(jobs) - args.limit} more (use --limit)")
    return 0


def cmd_history(args) -> int:
    store = Store(args.db)
    kind = {"job": "jobs", "node": "nodes", "reservation": "reservations", "partition": "partitions"}[args.kind]
    rows = store.history(kind, args.id)
    if not rows:
        print(f"No recorded history for {args.kind} {args.id}.")
        return 1
    for ts, field, old, new in rows:
        print(f"{fmt_time(ts)}  {field}: {old} -> {new}")
    return 0


def cmd_explain(args) -> int:
    st = _state(args)
    hist = None
    if os.path.exists(args.db):
        try:
            hist = Store(args.db).history("jobs", args.job)
        except Exception:
            hist = None
    res = explain(st, args.job, depth=args.depth, history=hist)
    if args.json:
        json.dump(res, sys.stdout, indent=1, default=str)
    else:
        print("\n".join(res["lines"]))
    return 0 if res.get("found") else 1


def _scenario_from_args(args) -> dict:
    sc: dict = {}
    if args.scenario:
        with open(args.scenario) as fh:
            sc = json.load(fh)
    for spec in args.drain or []:
        sc.setdefault("drain", []).append({"nodes": spec, "from": args.start, "until": args.until})
    for spec in args.submit or []:
        kv = dict(item.split("=", 1) for item in spec.split(","))
        sc.setdefault("submit", []).append(kv)
    if args.cancel:
        sc.setdefault("cancel", []).extend(args.cancel)
    for spec in args.resume or []:
        sc.setdefault("resume", []).append(spec)
    for spec in args.add_nodes or []:
        names, _, like = spec.partition(":like=")
        sc.setdefault("add_nodes", []).append({"names": names, "like": like})
    for spec in args.priority or []:
        jid, _, prio = spec.partition("=")
        sc.setdefault("priority", {})[jid] = int(prio)
    return sc


def cmd_whatif(args) -> int:
    st = _state(args)
    sc = _scenario_from_args(args)
    if not sc:
        sys.exit("Give a change to test: --drain, --submit, --cancel, --resume, --add-nodes, --priority or --scenario.")
    base = plan(st, args.depth)
    alt = plan(apply_scenario(st, sc), args.depth)
    res = compare(base, alt)
    if args.json:
        json.dump(res, sys.stdout, indent=1, default=str)
    else:
        print(f"Planned {len(base.order)} pending job(s) from state at {fmt_time(st['ts'])}.")
        print(f"Delayed: {res['delayed']}   sooner: {res['sooner']}   can no longer be placed: {res['unplaceable']}")
        if res["delayed"]:
            print(f"Median delay {fmt_dur(res['median_delay'])}, worst {fmt_dur(res['max_delay'])}, "
                  f"{res['node_hours_delayed']:.1f} node-hours pushed back.")
        for c in res["running_conflicts"]:
            print(f"Running job {c['id']} holds {compress_hostlist(c['nodes'])} until {fmt_time(c['ends'])}, "
                  f"past the start of {'the drain window' if c['window'].startswith('scenario-drain') else c['window']}.")
        for jid, start in res["new_jobs"].items():
            print(f"New job {jid}: " + (f"starts {fmt_time(start)} (in {fmt_dur(start - st['ts'])})" if start
                                        else f"cannot be placed ({alt.unplanned.get(jid, '')})"))
        rows = sorted((r for r in res["jobs"] if abs(r["delta"]) > 1), key=lambda r: -r["delta"])
        if rows:
            print(f"\n  {'JOBID':<10}{'USER':<10}{'N':>3}  {'WAS':<20}{'NOW':<20}CHANGE")
            for r in rows[: args.limit]:
                ch = "not placeable" if r["delta"] == INF else ("+" + fmt_dur(r["delta"]) if r["delta"] > 0
                                                               else fmt_dur(r["delta"]))
                print(f"  {r['id']:<10}{(r['user'] or '')[:9]:<10}{r['nodes']:>3}  {fmt_time(r['base']):<20}"
                      f"{fmt_time(r['alt']) if r['alt'] else '-':<20}{ch}")
    if args.fail_over is not None and (res["max_delay"] > parse_dur(args.fail_over) or res["unplaceable"]):
        return 2
    return 0


def parse_dur(s) -> int:
    from .util import parse_duration
    return parse_duration(s)


def cmd_plan(args) -> int:
    st = _state(args)
    p = plan(st, args.depth)
    print(f"  {'JOBID':<10}{'USER':<10}{'N':>3}{'GPU':>4}  {'PLANNED':<20}{'SLURM SAYS':<20}NODES")
    for jid in p.order[: args.limit]:
        j = st["jobs"][jid]
        pl = p.placed.get(jid)
        print(f"  {jid:<10}{j['user'][:9]:<10}{j['nodes']:>3}{j['gpus']:>4}  "
              f"{fmt_time(pl.start) if pl else 'unplanned':<20}{fmt_time(j['start']) if j['start'] else '-':<20}"
              f"{compress_hostlist(pl.nodes) if pl else p.unplanned.get(jid, '')}")
    return 0


def cmd_trust(args) -> int:
    events = []
    if os.path.exists(args.db):
        events += trust.events_from_store(Store(args.db), since=time.time() - args.days * 86400)
    for path in args.events or []:
        events += trust.load_jsonl(path)
    for spec in args.log or []:
        node, _, path = spec.partition("=")
        with open(path, errors="replace") as fh:
            events += trust.events_from_log(fh, node)
    scores = trust.score(events, half_life_days=args.half_life)
    if args.json:
        json.dump(scores, sys.stdout, indent=1)
        return 0
    print(f"  {'NODE':<14}{'SCORE':>6}  {'TIER':<14}{'FAULTS':>6}  {'WORST':<16}BACK TO TRUSTED")
    for node, s in sorted(scores.items(), key=lambda kv: kv[1]["score"]):
        back = trust.days_until(s["penalty"], 80, args.half_life)
        print(f"  {node:<14}{s['score']:>6}  {s['tier']:<14}{s['events']:>6}  {s['worst']:<16}"
              f"{'now' if back == 0 else f'{back:.1f} clean days'}")
    if not scores:
        print("  no faults on record: every node is trusted")
    if args.commands or args.apply:
        st = _state(args)
        cmds = trust.commands(scores, st["nodes"], args.base_weight)
        for c in cmds:
            print(" ".join(c))
        if args.apply:
            for err in trust.apply(cmds):
                print(err, file=sys.stderr)
    return 0


def cmd_gov(args) -> int:
    cfg = governor.load_config(args.config)
    if args.loop:
        governor.run_forever(cfg, args.apply)
        return 0
    memos = {}
    if os.path.exists(args.state):
        with open(args.state) as fh:
            memos = json.load(fh)
    governor.run_once(cfg, memos, args.apply)
    os.makedirs(os.path.dirname(os.path.abspath(args.state)), exist_ok=True)
    with open(args.state, "w") as fh:
        json.dump(memos, fh)
    return 0


def cmd_fp(args) -> int:
    hist = fingerprint.History(args.history)
    if args.action == "ingest":
        n = fingerprint.ingest(hist, args.since, args.scripts_dir)
        print(f"Recorded {n} finished job(s).")
        return 0
    if args.action == "advise":
        with open(args.script) as fh:
            text = fh.read()
        user = args.user or os.environ.get("USER", "")
        match, runs = hist.lookup(*fingerprint.fingerprints(text, user))
        adv = fingerprint.advise(runs, match, fingerprint.requested(text))
        if args.json:
            json.dump(adv, sys.stdout, indent=1)
        else:
            for line in adv["lines"]:
                print(line)
            for w in adv["warnings"]:
                print("WARNING: " + w)
        return 3 if adv["warnings"] and args.strict else 0
    if args.action == "shrink":
        st = _state(args)
        running = [j for j in st["jobs"].values() if j["state"] == "RUNNING"]
        for s in fingerprint.shrink_commands(running, hist):
            print(f"# job {s['id']}: {s['from_mb']} MB/node held, {s['runs']} completed runs never passed "
                  f"{int(s['to_mb'] / 1.25)} MB")
            print(" ".join(s["command"]))
            if args.apply:
                subprocess.run(s["command"])
        return 0
    return 1


def cmd_ckpt(args) -> int:
    """Called from inside a job right after it writes a checkpoint."""
    jid = args.job or os.environ.get("SLURM_JOB_ID")
    if not jid:
        sys.exit("Not inside a job and no --job given.")
    return kernel.mark_checkpoint(jid, int(time.time()))


def cmd_knode(args) -> int:
    """Kernel probes on a compute node."""
    a = args.action
    if a == "check":
        bad = 0
        for what, ok, detail in kernel.preflight() + kernel.preflight_extras():
            print(f"  {'ok  ' if ok else 'NO  '} {what:<24} {detail}")
            bad += 0 if ok else 1
        return 1 if bad else 0
    if a == "load":
        kernel.load_all(args.objects, watch=args.fs or kernel.DEFAULT_WATCH, all_fs=args.all_fs,
                        ckpt_min_mb=args.ckpt_min_mb, faults=not args.no_faults)
        extras = [x for x in args.extras.split(",") if x]
        bad = [x for x in extras if x not in kernel.EXTRAS]
        if bad:
            sys.exit(f"unknown --with value(s): {', '.join(bad)}; choose from {', '.join(kernel.EXTRAS)}")
        for x in extras:
            try:
                if x == "oom":
                    kernel.load_oom(args.objects)
                    print("wwoom loaded")
                elif x == "net":
                    print(f"wwnet loaded and attached to {kernel.load_net(args.objects)}")
                elif x == "strays":
                    kernel.load_strays(args.objects, args.enforce, args.uid_min, args.allow_uid or [])
                    print("wwstray loaded, " + ("REFUSING execs outside jobs" if args.enforce else "recording only"))
            except kernel.KernelError as exc:
                kernel.unload({"oom": "wwoom", "net": "wwnet", "strays": "wwstray"}[x])
                print(f"{x} skipped: {exc}")
        return 0
    if a == "net":
        scope = kernel.find_scope()[0]
        path = kernel.map_path("wwnet", "ww_net")
        first = kernel.read_net(kernel.dump(path), kernel.jobs_by_cgid(scope))
        time.sleep(args.interval)
        rows = kernel.net_rates(first, kernel.read_net(kernel.dump(path), kernel.jobs_by_cgid(scope)), args.interval)
        print(f"  {'JOB':<12}{'RX Mbit/s':>11}{'TX Mbit/s':>11}{'PKTS/s':>10}")
        for r in rows[: args.limit]:
            print(f"  {r['job']:<12}{r['rx_mbit_s']:>11.1f}{r['tx_mbit_s']:>11.1f}{r['pkts_s']:>10.0f}")
        return 0
    if a == "strays":
        ev, _, lost = kernel.read_strays(kernel.dump(kernel.map_path("wwstray", "ww_stray_seq")),
                                         kernel.dump(kernel.map_path("wwstray", "ww_stray_log")), 0, "")
        print(f"  {'UID':<8}{'COUNT':>6}{'DENIED':>8}  {'LAST':<20}PROGRAM (started by)")
        for r in kernel.summarise_strays(ev)[: args.limit]:
            print(f"  {r['uid']:<8}{r['count']:>6}{r['denied']:>8}  {fmt_time(r['last']):<20}{r['file']} ({r['by']})")
        if lost:
            print(f"  {lost} older event(s) have scrolled out of the log")
        return 0
    if a == "energy":
        if args.dir:
            c = energy.cluster_power(args.dir)
            print(f"{c['fresh']} node(s) reporting: {c['kw']:.1f} kW measured, {c['unattributed_kw']:.1f} kW not "
                  "attributed to a job")
            rows = c["jobs"]
        else:
            scope = kernel.find_scope()[0]
            first = energy.sample(scope, kernel.CGROOT)
            time.sleep(args.interval)
            res = energy.step(first, energy.sample(scope, kernel.CGROOT), energy.query_gpus(), args.overhead)
            print(f"node: {res['node_w']:.0f} W measured over {res['seconds']} s, "
                  f"{res['unattributed_w']:.0f} W not attributed to a job")
            rows = res["jobs"]
        print(f"  {'JOB':<12}{'WATTS':>8}{'CPU+MEM':>9}{'GPU':>8}")
        for r in rows[: args.limit]:
            print(f"  {r['job']:<12}{r['watts']:>8.0f}{r['cpu_w']:>9.0f}{r['gpu_w']:>8.0f}")
        return 0
    if a == "unload":
        kernel.unload_all()
        return 0
    if a == "top":
        if args.dir:
            rows, fresh, stale = kernel.cluster_rates(args.dir)
            print(f"{fresh} node(s) reporting" + (f", {stale} stale" if stale else ""))
        else:
            scope = kernel.find_scope()[0]
            first = kernel.read_io(kernel.dump(kernel.map_path("wwjob", "ww_io")), kernel.jobs_by_cgid(scope))
            time.sleep(args.interval)
            cur = kernel.read_io(kernel.dump(kernel.map_path("wwjob", "ww_io")), kernel.jobs_by_cgid(scope))
            rows = kernel.io_rates(first, cur, args.interval)
        print(f"  {'JOB':<12}{'FS':<10}{'READ MB/s':>10}{'WRITE MB/s':>11}{'CALLS/s':>10}{'OPEN+SYNC/s':>12}")
        for r in rows[: args.limit]:
            print(f"  {r['job']:<12}{r['fs']:<10}{r['read_mb_s']:>10.1f}{r['write_mb_s']:>11.1f}"
                  f"{r['ops_s']:>10.0f}{r['meta_s']:>12.0f}")
        return 0
    if a == "agent":
        state: dict = {}
        while True:
            try:
                kernel.agent_step(state, args.io_dir, args.faults, not args.no_mark,
                                  None if args.any_large_file else args.pattern)
                kernel.agent_extras(state, args.ooms, args.strays)
            except kernel.KernelError as exc:
                print(f"agent: {exc}", file=sys.stderr, flush=True)
            if args.power_dir:
                try:
                    scope = state.get("scope") or kernel.find_scope()[0]
                    cur = energy.sample(scope, kernel.CGROOT)
                    if "power" in state:
                        energy.write_node_power(args.power_dir, energy.step(state["power"], cur, energy.query_gpus(),
                                                                            args.overhead))
                    state["power"] = cur
                except (kernel.KernelError, OSError) as exc:
                    print(f"agent: power: {exc}", file=sys.stderr, flush=True)
            if args.once:
                return 0
            time.sleep(args.interval)
    if a == "sched-load":
        kernel.sched_load(os.path.join(args.objects, "wwsched.bpf.o"))
        print("wwsched registered:", kernel.sched_state())
        return 0
    if a == "sched-unload":
        print("wwsched unloaded" if kernel.sched_unload() else "wwsched was not loaded")
        return 0
    if a == "sched-status":
        st = kernel.sched_state()
        print(st)
        if st.get("ops") == "wwsched":
            stats = kernel.read_sched_stats(kernel.parse_dump(
                kernel.bpftool("-j", "map", "dump", "name", "ww_sched_stats")))
            for k, v in stats.items():
                print(f"  {k:<18}{v}")
        return 0
    return 1


def cmd_tide(args) -> int:
    with open(args.config) as fh:
        cfg = json.load(fh)
    memo: dict = {}
    while True:
        st = _state(args)
        d = tide.demand(st, cfg["partition"])
        if "slurm_nodes" not in memo:
            memo["slurm_nodes"] = d["nodes"]
        dec = tide.decide(d, cfg, memo)
        print(f"{fmt_time(time.time())} slurm busy={d['busy']} idle={d['idle']} waiting={d['pending_nodes']} "
              f"-> slurm_nodes={dec['slurm_nodes']} inference_replicas={dec['inference_replicas']} ({dec['reason']})",
              flush=True)
        if dec["changed"]:
            cmds = tide.kubectl_commands(dec, cfg)
            for c in cmds:
                print("  " + " ".join(c))
            if args.apply:
                for err in tide.apply(cmds):
                    print(err, file=sys.stderr)
        if not args.loop:
            return 0
        time.sleep(int(cfg.get("interval", 60)))


def cmd_workloads(args) -> int:
    st = _state(args)
    if args.pods:
        with open(args.pods) as fh:
            raw = fh.read()
    else:
        raw = subprocess.run(["kubectl", "get", "pods", "-A", "-o", "json"], capture_output=True, text=True).stdout
    rows = tide.workloads(st, tide.pods_by_node(raw, args.job_annotation))
    print(f"  {'NODE':<16}{'KIND':<7}{'GPU':>4}  {'OWNER':<14}ID")
    for r in rows:
        print(f"  {r['node']:<16}{r['kind']:<7}{r['gpus']:>4}  {r['owner'][:13]:<14}{r['id']}")
    return 0


def build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(prog="wwslurm", description="Wirewalk Slurm tools")
    ap.add_argument("--version", action="version", version=__version__)
    ap.add_argument("--db", default=default_path(), help="event store path (default %(default)s, env WWSLURM_DB)")
    sub = ap.add_subparsers(dest="cmd", required=True)

    def src(p):
        p.add_argument("--snapshot", help="read state from a snapshot file instead of the controller")
        p.add_argument("--at", help="use recorded state at this time (ISO time, epoch, or offset like -2h)")

    p = sub.add_parser("record", help="record every change in cluster state")
    p.add_argument("--interval", type=float, default=15)
    p.add_argument("--once", action="store_true")
    p.add_argument("--count", type=int, default=0)
    p.add_argument("--keep-days", type=float, default=90)
    p.add_argument("-v", "--verbose", action="store_true")
    p.set_defaults(fn=cmd_record)

    p = sub.add_parser("snapshot", help="save the current (or a recorded) state to a file")
    src(p)
    p.add_argument("-o", "--out")
    p.set_defaults(fn=cmd_snapshot)

    p = sub.add_parser("replay", help="show the cluster as it was at a past moment")
    p.add_argument("--at")
    p.add_argument("--since")
    p.add_argument("--events", action="store_true", help="list recorded changes instead of a state table")
    p.add_argument("--kind", choices=["jobs", "nodes", "partitions", "reservations", "licenses"])
    p.add_argument("--limit", type=int, default=40)
    p.add_argument("--json", action="store_true")
    p.set_defaults(fn=cmd_replay)

    p = sub.add_parser("history", help="every recorded change to one job, node or reservation")
    p.add_argument("kind", choices=["job", "node", "reservation", "partition"])
    p.add_argument("id")
    p.set_defaults(fn=cmd_history)

    p = sub.add_parser("explain", help="say why a job is waiting")
    p.add_argument("job")
    src(p)
    p.add_argument("--depth", type=int, default=1000)
    p.add_argument("--json", action="store_true")
    p.set_defaults(fn=cmd_explain)

    p = sub.add_parser("plan", help="planned start time of every pending job")
    src(p)
    p.add_argument("--depth", type=int, default=1000)
    p.add_argument("--limit", type=int, default=50)
    p.set_defaults(fn=cmd_plan)

    p = sub.add_parser("whatif", help="test a change against the queue before making it")
    src(p)
    p.add_argument("--scenario", help="JSON scenario file")
    p.add_argument("--drain", action="append", metavar="NODES")
    p.add_argument("--start", default="now", help="start of the --drain window")
    p.add_argument("--until", help="end of the --drain window (default: open-ended)")
    p.add_argument("--submit", action="append", metavar="k=v,...",
                   help="hypothetical job, e.g. partition=gpu,nodes=2,gpus=8,time=4h,priority=top")
    p.add_argument("--cancel", action="append", metavar="JOBID")
    p.add_argument("--resume", action="append", metavar="NODES")
    p.add_argument("--add-nodes", action="append", metavar="NAMES:like=NODE")
    p.add_argument("--priority", action="append", metavar="JOBID=PRIO")
    p.add_argument("--depth", type=int, default=1000)
    p.add_argument("--limit", type=int, default=25)
    p.add_argument("--fail-over", metavar="DURATION",
                   help="exit 2 if any job is delayed longer than this (for CI)")
    p.add_argument("--json", action="store_true")
    p.set_defaults(fn=cmd_whatif)

    p = sub.add_parser("trust", help="node trust scores from recorded faults")
    src(p)
    p.add_argument("--days", type=float, default=90)
    p.add_argument("--half-life", type=float, default=14)
    p.add_argument("--events", action="append", help="JSON-lines fault file: {ts,node,kind}")
    p.add_argument("--log", action="append", metavar="NODE=FILE", help="kernel log to scan for one node")
    p.add_argument("--base-weight", type=int, default=1)
    p.add_argument("--commands", action="store_true", help="print the scontrol commands")
    p.add_argument("--apply", action="store_true", help="run them")
    p.add_argument("--json", action="store_true")
    p.set_defaults(fn=cmd_trust)

    p = sub.add_parser("gov", help="budget governor for storage load and power")
    p.add_argument("config")
    p.add_argument("--apply", action="store_true", help="change the license reservations (default: print only)")
    p.add_argument("--loop", action="store_true")
    p.add_argument("--state", default="/var/lib/wwslurm/gov-state.json",
                   help="where single runs keep their memory between invocations")
    p.set_defaults(fn=cmd_gov)

    p = sub.add_parser("fp", help="job fingerprints: history, advice, memory shrink")
    p.add_argument("action", choices=["ingest", "advise", "shrink"])
    p.add_argument("script", nargs="?")
    src(p)
    p.add_argument("--history", default=os.environ.get("WWSLURM_HISTORY", "/var/lib/wwslurm/history.db"))
    p.add_argument("--since", default="now-7days")
    p.add_argument("--scripts-dir")
    p.add_argument("--user")
    p.add_argument("--strict", action="store_true", help="exit 3 when there are warnings")
    p.add_argument("--apply", action="store_true")
    p.add_argument("--json", action="store_true")
    p.set_defaults(fn=cmd_fp)

    p = sub.add_parser("ckpt", help="mark a checkpoint from inside a job (for lost-work preemption)")
    p.add_argument("--job")
    p.set_defaults(fn=cmd_ckpt)

    p = sub.add_parser("knode", help="kernel probes on a compute node: per-job I/O, checkpoints, faults, scheduler")
    p.add_argument("action", choices=["check", "load", "unload", "top", "net", "energy", "strays", "agent",
                                      "sched-load", "sched-unload", "sched-status"])
    p.add_argument("--with", dest="extras", default="oom",
                   help="extra probes to load, comma separated: oom,net,strays (default: oom)")
    p.add_argument("--enforce", action="store_true",
                   help="strays: refuse programs started outside a job (default: record only)")
    p.add_argument("--uid-min", type=int, default=1000, help="strays: lowest uid that is checked")
    p.add_argument("--allow-uid", action="append", type=int, help="strays: uid allowed outside jobs; repeatable")
    p.add_argument("--ooms", help="agent: append OOM records to this JSON-lines file")
    p.add_argument("--strays", help="agent: append stray-program records to this JSON-lines file")
    p.add_argument("--power-dir", help="agent: publish this node's per-job power here (shared directory)")
    p.add_argument("--overhead", type=float, default=1.0,
                   help="energy: multiply measured watts by this to match a PDU reading")
    p.add_argument("--objects", default="/usr/local/lib/wwslurm/bpf", help="directory holding the *.bpf.o files")
    p.add_argument("--fs", action="append", help="filesystem to count (name or magic); repeatable")
    p.add_argument("--all-fs", action="store_true", help="count every filesystem")
    p.add_argument("--ckpt-min-mb", type=int, default=64, help="closed files this large count as checkpoints")
    p.add_argument("--no-faults", action="store_true")
    p.add_argument("--interval", type=float, default=10)
    p.add_argument("--limit", type=int, default=20)
    p.add_argument("--dir", help="top, energy: read every node's file from this directory")
    p.add_argument("--io-dir", help="agent: publish this node's per-job rates here (shared directory)")
    p.add_argument("--faults", help="agent: append fault events to this JSON-lines file")
    p.add_argument("--no-mark", action="store_true", help="agent: do not report checkpoints to Slurm")
    p.add_argument("--pattern", default=kernel.DEFAULT_CKPT_PATTERN,
                   help="agent: file names that count as checkpoints (regex)")
    p.add_argument("--any-large-file", action="store_true", help="agent: skip the file-name test")
    p.add_argument("--once", action="store_true")
    p.set_defaults(fn=cmd_knode)

    p = sub.add_parser("tide", help="Slinky: lend idle GPU nodes to inference and take them back")
    p.add_argument("config")
    src(p)
    p.add_argument("--apply", action="store_true")
    p.add_argument("--loop", action="store_true")
    p.set_defaults(fn=cmd_tide)

    p = sub.add_parser("workloads", help="Slurm jobs and Kubernetes pods in one table")
    src(p)
    p.add_argument("--pods", help="file with `kubectl get pods -A -o json` output")
    p.add_argument("--job-annotation", help="pod annotation that carries a Slurm job id, if your site sets one")
    p.set_defaults(fn=cmd_workloads)
    return ap


def main(argv=None) -> int:
    args = build_parser().parse_args(argv)
    try:
        return args.fn(args) or 0
    except BrokenPipeError:
        return 0
    except (RuntimeError, FileNotFoundError, PermissionError) as exc:
        print(f"wwslurm: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
