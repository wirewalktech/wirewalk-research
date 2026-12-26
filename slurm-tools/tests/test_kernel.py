"""User-space side of the kernel probes. Nothing here loads eBPF; the maps are
fed in the byte format bpftool prints."""
import json
import os
import shutil
import struct
import subprocess

import pytest

from wwslurm import governor, kernel as k, trust

KDIR = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "kernel")


def hexlist(b):
    return [f"0x{x:02x}" for x in b]


def dump_json(entries, percpu=False):
    out = []
    for key, vals in entries:
        if percpu:
            out.append({"key": hexlist(key), "values": [{"cpu": i, "value": hexlist(v)} for i, v in enumerate(vals)]})
        else:
            out.append({"key": hexlist(key), "value": hexlist(vals[0])})
    return json.dumps(out)


@pytest.mark.skipif(not shutil.which("cc"), reason="needs a C compiler")
def test_python_layouts_match_the_c_header(tmp_path):
    src = tmp_path / "t.c"
    src.write_text('''#include <stdio.h>
#include <stddef.h>
#include <linux/types.h>
#include "ww_common.h"
int main(void) {
  printf("%zu %zu %zu %zu %zu %zu\\n", sizeof(struct ww_cfg), sizeof(struct ww_io_key), sizeof(struct ww_io_val),
         sizeof(struct ww_ckpt_val), sizeof(struct ww_fault_ev), sizeof(struct ww_wr_val));
  printf("%zu %zu %zu %zu\\n", offsetof(struct ww_cfg, scope_level), offsetof(struct ww_cfg, ckpt_min_bytes),
         offsetof(struct ww_ckpt_val, name), offsetof(struct ww_fault_ev, text));
  printf("%d %d\\n", WW_FAULT_SLOTS, WW_FAULT_TEXT);
  return 0; }''')
    exe = tmp_path / "t"
    subprocess.run(["cc", "-I", KDIR, str(src), "-o", str(exe)], check=True)
    sizes, offs, consts = [list(map(int, l.split())) for l in subprocess.run([str(exe)], capture_output=True,
                                                                             text=True).stdout.splitlines()]
    assert sizes[:5] == [k.CFG.size, k.IO_KEY.size, k.IO_VAL.size, k.CKPT_VAL.size, k.FAULT_EV.size]
    assert offs == [8, 16, 24, 24]
    assert consts == [k.FAULT_SLOTS, 104]


def test_parse_bpftool_dump_plain_and_percpu():
    plain = dump_json([(b"\x01\x00\x00\x00", [b"\x05" + b"\0" * 7])])
    assert k.parse_dump(plain) == [(b"\x01\x00\x00\x00", [b"\x05" + b"\0" * 7])]
    per = dump_json([(b"\x02" * 16, [b"\x01" * 48, b"\x02" * 48])], percpu=True)
    key, vals = k.parse_dump(per)[0]
    assert key == b"\x02" * 16 and len(vals) == 2 and vals[1] == b"\x02" * 48
    assert k.parse_dump("") == [] and k.parse_dump("[]") == []
    assert k.hexargs(b"\x00\xff\x10") == ["00", "ff", "10"]


def test_io_is_summed_across_cpus_and_named(tmp_path):
    gpfs, nfs = k.FS_MAGIC["gpfs"], k.FS_MAGIC["nfs"]
    entries = [
        (k.IO_KEY.pack(101, gpfs), [k.IO_VAL.pack(1000, 2000, 1, 2, 3, 0), k.IO_VAL.pack(500, 0, 1, 0, 0, 1)]),
        (k.IO_KEY.pack(102, nfs), [k.IO_VAL.pack(7, 0, 1, 0, 0, 0)]),
        (k.IO_KEY.pack(999, 0xABCD), [k.IO_VAL.pack(1, 1, 1, 1, 1, 1)]),
    ]
    io = k.read_io(k.parse_dump(dump_json(entries, percpu=True)), {101: "5001", 102: "5002"})
    assert io[("5001", "gpfs")] == {"rbytes": 1500, "wbytes": 2000, "rcalls": 2, "wcalls": 2, "opens": 3, "fsyncs": 1}
    assert ("5002", "nfs") in io and ("cg999", "0xabcd") in io


def test_io_rates_and_counter_restart():
    z = dict.fromkeys(k.IO_FIELDS, 0)
    a = {("1", "gpfs"): dict(z, rbytes=10 ** 9, rcalls=100), ("2", "gpfs"): dict(z, wbytes=10 ** 8)}
    b = {("1", "gpfs"): dict(z, rbytes=3 * 10 ** 9, rcalls=300, opens=50),
         ("2", "gpfs"): dict(z, wbytes=10 ** 8), ("3", "nfs"): dict(z, wbytes=5 * 10 ** 7, wcalls=10)}
    rows = k.io_rates(a, b, 10.0)
    assert [r["job"] for r in rows] == ["1", "3"]           # job 2 did nothing in the interval
    assert rows[0]["read_mb_s"] == 200.0 and rows[0]["ops_s"] == 20 and rows[0]["meta_s"] == 5
    assert rows[1]["write_mb_s"] == 5.0
    restarted = k.io_rates(b, {("1", "gpfs"): dict(z, rbytes=10 ** 7)}, 10.0)
    assert restarted[0]["read_mb_s"] == 1.0                 # never a negative rate
    assert k.io_rates(a, b, 0) == []


def fake_cgroup_tree(root, jobs=(41, 42), scope="slurmstepd.scope"):
    root.mkdir(parents=True, exist_ok=True)
    (root / "cgroup.controllers").write_text("cpu io memory\n")
    sc = root / "system.slice" / scope
    for j in jobs:
        (sc / f"job_{j}" / "step_0" / "user").mkdir(parents=True)
    return sc


def test_find_scope_and_job_ids_use_inode_numbers(tmp_path):
    sc = fake_cgroup_tree(tmp_path)
    path, level, cgid = k.find_scope(str(tmp_path))
    assert path == str(sc) and level == 2 and cgid == os.stat(sc).st_ino
    jobs = k.jobs_by_cgid(path)
    assert jobs == {os.stat(sc / "job_41").st_ino: "41", os.stat(sc / "job_42").st_ino: "42"}


def test_find_scope_per_node_scope_name_and_errors(tmp_path):
    a = tmp_path / "a"
    a.mkdir()
    sc = fake_cgroup_tree(a, scope="gpu01_slurmstepd.scope")
    assert k.find_scope(str(a))[0] == str(sc)
    b = tmp_path / "b"
    b.mkdir()
    with pytest.raises(k.KernelError, match="cgroup v2"):
        k.find_scope(str(b))
    (b / "cgroup.controllers").write_text("")
    with pytest.raises(k.KernelError, match="no Slurm job cgroup"):
        k.find_scope(str(b))


def test_node_rate_files_merge_and_feed_the_governor(tmp_path):
    d = str(tmp_path)
    row = lambda job, r, w: {"job": job, "fs": "gpfs", "read_mb_s": r, "write_mb_s": w, "ops_s": 10.0, "meta_s": 2.0}
    k.write_node_rates(d, [row("7", 100.0, 50.0)], node="gpu01", now=1000)
    k.write_node_rates(d, [row("7", 200.0, 0.0), row("8", 5.0, 5.0)], node="gpu02", now=1000)
    k.write_node_rates(d, [row("9", 999.0, 999.0)], node="gpu03", now=100)        # stale
    rows, fresh, stale = k.cluster_rates(d, max_age=120, now=1050)
    assert (fresh, stale) == (2, 1)
    assert rows[0]["job"] == "7" and rows[0]["read_mb_s"] == 300.0 and rows[0]["nodes"] == 2
    import time
    for n in ("gpu01", "gpu02"):
        doc = json.load(open(os.path.join(d, n + ".json")))
        doc["ts"] = time.time()
        json.dump(doc, open(os.path.join(d, n + ".json"), "w"))
    cfg = {"dir": d, "filesystem": "gpfs"}
    assert k.probe_jobio(cfg, {}) == 360.0
    assert k.probe_jobio(dict(cfg, metric="meta_s"), {}) == 6.0
    assert k.probe_jobio(dict(cfg, filesystem="lustre"), {}) == 0.0
    with pytest.raises(RuntimeError, match="only 2 node"):
        k.probe_jobio(dict(cfg, min_nodes=3), {})
    budget = {"name": "io", "license": "io_gpfs0", "total": 100, "probe": dict(cfg, type="jobio"),
              "levels": [{"above": 0, "allow": 100}, {"above": 300, "allow": 40}]}
    dec = governor.run_once({"budgets": [budget]}, {}, apply=False, log=lambda *_: None)[0]
    assert dec["value"] == 360.0 and dec["allowed"] == 40


def test_checkpoints_convert_time_filter_names_and_report_once():
    name = lambda s: s.encode().ljust(48, b"\0")
    entries = [(struct.pack("<Q", 101), [k.CKPT_VAL.pack(90 * 10 ** 9, 3 << 30, 4, name("epoch_12.ckpt"))]),
               (struct.pack("<Q", 102), [k.CKPT_VAL.pack(95 * 10 ** 9, 1 << 30, 1, name("shard-00017.parquet"))]),
               (struct.pack("<Q", 555), [k.CKPT_VAL.pack(1, 1, 1, name("x.pt"))])]       # cgroup of no known job
    ck = k.read_ckpts(entries, {101: "7001", 102: "7002"}, now_wall=1_800_000_000, now_mono=100.0)
    assert set(ck) == {"7001", "7002"}
    assert ck["7001"] == {"ts": 1_799_999_990.0, "bytes": 3 << 30, "count": 4, "name": "epoch_12.ckpt"}
    marked = {}
    assert k.new_ckpts(ck, marked) == [("7001", 1_799_999_990)]      # the parquet shard is not a checkpoint
    assert k.new_ckpts(ck, marked) == []                             # reported once
    ck["7001"]["count"] = 5
    ck["7001"]["ts"] += 600
    assert k.new_ckpts(ck, marked) == [("7001", 1_800_000_590)]
    assert ("7002", 1_799_999_995) in k.new_ckpts(ck, {}, pattern=None)


def fault_maps(events, seq):
    log = []
    for n, (mono, kind, text) in events.items():
        log.append((struct.pack("<I", n % k.FAULT_SLOTS),
                    [k.FAULT_EV.pack(mono, kind, 3, 0x9C00, text.encode().ljust(104, b"\0"))]))
    return [(struct.pack("<I", 0), [struct.pack("<Q", seq)])], log


def test_faults_are_classified_filtered_and_read_once():
    evs = {0: (10 * 10 ** 9, 5, "NVRM: Xid (PCI:0000:3b:00): 79, pid=1, GPU has fallen off the bus."),
           1: (11 * 10 ** 9, 2, "CPU_SrcID#0_MC#0_Chan#1_DIMM#0"),
           2: (12 * 10 ** 9, 6, "ib0"), 3: (13 * 10 ** 9, 6, "veth9a1"), 4: (14 * 10 ** 9, 4, ""),
           5: (15 * 10 ** 9, 5, "NVRM: Xid (PCI:0000:3b:00): 31, pid=9, MMU Fault")}
    seq, log = fault_maps(evs, 6)
    out, new_seq, lost = k.read_faults(seq, log, 0, "gpu07", now_wall=2000.0, now_mono=20.0)
    assert new_seq == 6 and lost == 0
    assert [(e["kind"], e["node"]) for e in out] == [("xid_fatal", "gpu07"), ("ecc_uncorrected", "gpu07"),
                                                     ("link_flap", "gpu07"), ("mce_uncorrected", "gpu07"),
                                                     ("xid_other", "gpu07")]
    assert out[0]["ts"] == 1990.0 and out[2]["detail"] == "ib0" and "0x9c00" in out[3]["detail"]
    assert k.read_faults(seq, log, 6, "gpu07")[0] == []
    scores = trust.score(out, now=2000.0)
    assert scores["gpu07"]["tier"] == "ww_suspect"


def test_fault_ring_wraparound_reload_and_link_dedup():
    evs = {n: (n * 10 ** 9, 1, f"DIMM#{n}") for n in range(300 - k.FAULT_SLOTS, 300)}
    seq, log = fault_maps(evs, 300)
    out, new_seq, lost = k.read_faults(seq, log, 10, "n1", now_wall=1000.0, now_mono=400.0)
    assert len(out) == k.FAULT_SLOTS and lost == 300 - 10 - k.FAULT_SLOTS and out[0]["seq"] == 44
    seq2, log2 = fault_maps({0: (1, 1, "DIMM#0")}, 1)
    assert len(k.read_faults(seq2, log2, 300, "n1")[0]) == 1          # counter went backwards: probe reloaded
    flaps = [{"ts": t, "node": "n1", "kind": "link_flap", "detail": d} for t, d in
             ((100.0, "ib0"), (100.5, "ib0"), (130.0, "ib1"), (170.0, "ib0"))]
    kept = k.dedup_faults(flaps, {})
    assert [(e["ts"], e["detail"]) for e in kept] == [(100.0, "ib0"), (130.0, "ib1"), (170.0, "ib0")]


def test_mce_layout_check(tmp_path):
    d = tmp_path / "events" / "mce" / "mce_record"
    d.mkdir(parents=True)
    head = "\tfield:u64 mcgcap;\toffset:8;\tsize:8;\tsigned:0;\n\tfield:u64 mcgstatus;\toffset:16;\tsize:8;\tsigned:0;\n"
    (d / "format").write_text(head + "\tfield:u64 status;\toffset:24;\tsize:8;\tsigned:0;\n")
    assert k.mce_format_ok(str(tmp_path)) == (True, "status at offset 24")
    (d / "format").write_text(head + "\tfield:u64 status;\toffset:32;\tsize:8;\tsigned:0;\n")
    ok, why = k.mce_format_ok(str(tmp_path))
    assert not ok and "offset 32" in why
    assert k.mce_format_ok(str(tmp_path / "none"))[0] is False


def test_config_and_watch_commands(monkeypatch):
    calls = []
    monkeypatch.setattr(k, "bpftool", lambda *a, **kw: calls.append(a) or "")
    k.write_cfg("/p/ww_cfg", scope_cgid=0x1122, scope_level=2, all_fs=False, ckpt_min_bytes=64 << 20)
    a = calls[0]
    assert a[:6] == ("map", "update", "pinned", "/p/ww_cfg", "key", "hex") and a[6:10] == ("00",) * 4
    val = bytes(int(x, 16) for x in a[a.index("value") + 2:])
    assert k.CFG.unpack(val) == (0x1122, 2, 0, 64 << 20)
    k.watch_filesystems("/p/ww_fs", ["gpfs", "0x1234"])
    keys = [struct.unpack("<Q", bytes(int(x, 16) for x in c[6:14]))[0] for c in calls[1:]]
    assert keys == [0x47504653, 0x1234]


def test_sched_stats_sum_per_cpu():
    entries = [(struct.pack("<I", i), [struct.pack("<Q", v), struct.pack("<Q", v * 2)])
               for i, v in enumerate((100, 10, 3, 1))]
    assert k.read_sched_stats(entries) == {"job_enqueues": 300, "system_enqueues": 30, "preempt_kicks": 9,
                                           "guard_serves": 3}


def test_agent_step_end_to_end_with_fake_maps(tmp_path, monkeypatch):
    sc = fake_cgroup_tree(tmp_path / "cg")
    cg41 = os.stat(sc / "job_41").st_ino
    gpfs = k.FS_MAGIC["gpfs"]
    maps = {}
    monkeypatch.setattr(k, "dump", lambda path: maps.get(os.path.basename(path), []))
    monkeypatch.setattr(k, "BPFFS", str(tmp_path / "bpffs"))
    (tmp_path / "bpffs").mkdir()
    (tmp_path / "bpffs" / "ww_fault_seq").write_text("")
    marks = []
    monkeypatch.setattr(k, "mark_checkpoint", lambda job, epoch: marks.append((job, epoch)) or 0)
    t = [1000.0]
    monkeypatch.setattr(k.time, "time", lambda: t[0])

    state, io_dir, faults = {}, str(tmp_path / "io"), str(tmp_path / "f" / "faults.jsonl")
    maps["ww_io"] = [(k.IO_KEY.pack(cg41, gpfs), [k.IO_VAL.pack(0, 0, 0, 0, 0, 0)])]
    k.agent_step(state, io_dir, faults, True, cgroot=str(tmp_path / "cg"), log=lambda *_: None)
    assert not os.path.exists(io_dir)                       # first pass has no interval yet

    t[0] = 1010.0
    maps["ww_io"] = [(k.IO_KEY.pack(cg41, gpfs), [k.IO_VAL.pack(0, 2 * 10 ** 9, 0, 500, 1, 1)])]
    maps["ww_ckpt"] = [(struct.pack("<Q", cg41), [k.CKPT_VAL.pack(int(k.time.monotonic() * 1e9), 2 << 30, 1,
                                                                  b"model.safetensors".ljust(48, b"\0"))])]
    maps["ww_fault_seq"], maps["ww_fault_log"] = fault_maps({0: (int(k.time.monotonic() * 1e9), 2, "DIMM#3")}, 1)
    res = k.agent_step(state, io_dir, faults, True, cgroot=str(tmp_path / "cg"), log=lambda *_: None)
    assert res["rates"][0]["job"] == "41" and res["rates"][0]["write_mb_s"] == 200.0
    assert marks and marks[0][0] == "41" and abs(marks[0][1] - 1010) <= 1
    lines = [json.loads(l) for l in open(faults)]
    assert lines[0]["kind"] == "ecc_uncorrected" and open(faults + ".seq").read().strip() == "1"

    # a restarted agent picks up the sequence from disk and writes nothing twice
    k.agent_step({}, io_dir, faults, True, cgroot=str(tmp_path / "cg"), log=lambda *_: None)
    assert len(open(faults).readlines()) == 1
    assert trust.load_jsonl(faults)[0]["node"]
