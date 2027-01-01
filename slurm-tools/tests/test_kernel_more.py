"""Network accounting, stray programs, OOM forensics and per-job energy.
Nothing here loads eBPF or needs RAPL; maps and sysfs trees are faked."""
import json
import os
import shutil
import struct
import subprocess
import time

import pytest

from test_kernel import KDIR, fake_cgroup_tree
from wwslurm import energy as en, governor, kernel as k


@pytest.mark.skipif(not shutil.which("cc"), reason="needs a C compiler")
def test_new_layouts_match_the_c_header(tmp_path):
    src = tmp_path / "t.c"
    src.write_text('''#include <stdio.h>
#include <stddef.h>
#include <linux/types.h>
#include "ww_common.h"
int main(void) {
  printf("%zu %zu %zu %zu\\n", sizeof(struct ww_net_val), sizeof(struct ww_stray_cfg), sizeof(struct ww_stray_ev),
         sizeof(struct ww_oom_ev));
  printf("%zu %zu %zu %zu %d\\n", offsetof(struct ww_stray_ev, comm), offsetof(struct ww_stray_ev, file),
         offsetof(struct ww_oom_ev, total_vm_kb), offsetof(struct ww_oom_ev, comm), WW_EVT_SLOTS);
  return 0; }''')
    exe = tmp_path / "t"
    subprocess.run(["cc", "-I", KDIR, str(src), "-o", str(exe)], check=True)
    a, b = [list(map(int, l.split())) for l in subprocess.run([str(exe)], capture_output=True, text=True).stdout.splitlines()]
    assert a == [k.NET_VAL.size, k.STRAY_CFG.size, k.STRAY_EV.size, k.OOM_EV.size]
    assert b == [24, 40, 24, 56, k.EVT_SLOTS]


def ring(events, seq):
    return [(struct.pack("<I", 0), [struct.pack("<Q", seq)])], \
        [(struct.pack("<I", n % k.EVT_SLOTS), [raw]) for n, raw in events.items()]


def test_network_counters_and_rates():
    e = [(struct.pack("<Q", 11), [k.NET_VAL.pack(1000, 0, 10, 0), k.NET_VAL.pack(500, 250, 5, 2)]),
         (struct.pack("<Q", 77), [k.NET_VAL.pack(1, 1, 1, 1)])]
    a = k.read_net(e, {11: "900"})
    assert a["900"] == {"rx_bytes": 1500, "tx_bytes": 250, "rx_pkts": 15, "tx_pkts": 2} and "cg77" in a
    b = {"900": {"rx_bytes": 1500 + 125_000_000, "tx_bytes": 250, "rx_pkts": 1015, "tx_pkts": 2}, "cg77": a["cg77"]}
    rows = k.net_rates(a, b, 10.0)
    assert len(rows) == 1 and rows[0]["rx_mbit_s"] == 100.0 and rows[0]["pkts_s"] == 100.0
    assert k.net_rates(b, a, 10.0)[0]["job"] == "900"        # counters went backwards: no negative rates


def test_net_load_attaches_both_directions_and_unload_detaches(tmp_path, monkeypatch):
    cg = tmp_path / "cg"
    sc = fake_cgroup_tree(cg)
    pins = tmp_path / "pins"
    calls = []

    def fake(*a, **kw):
        calls.append(a)
        if a[:2] == ("prog", "loadall"):
            os.makedirs(os.path.join(a[3], "maps"))
            for n in ("ww_net_ingress", "ww_net_egress"):
                open(os.path.join(a[3], n), "w").close()
        return ""
    monkeypatch.setattr(k, "bpftool", fake)
    assert k.load_net("/obj", cgroot=str(cg), pin_root=str(pins)) == str(sc)
    assert "autoattach" not in calls[0]                       # cgroup programs are attached by hand
    level = struct.unpack("<I", bytes(int(x, 16) for x in calls[1][-4:]))[0]
    assert level == 3                                         # job_<id> sits one below the scope (level 2)
    attach = [c for c in calls if c[:2] == ("cgroup", "attach")]
    assert [(c[2], c[3], os.path.basename(c[5]), c[6]) for c in attach] == [
        (str(sc), "cgroup_inet_ingress", "ww_net_ingress", "multi"),
        (str(sc), "cgroup_inet_egress", "ww_net_egress", "multi")]
    with pytest.raises(k.KernelError, match="already loaded"):
        k.load_net("/obj", cgroot=str(cg), pin_root=str(pins))
    calls.clear()
    assert k.unload_net(cgroot=str(cg), pin_root=str(pins)) is True
    assert [c[3] for c in calls if c[:2] == ("cgroup", "detach")] == ["cgroup_inet_ingress", "cgroup_inet_egress"]
    assert not (pins / "wwnet").exists() and k.unload_net(cgroot=str(cg), pin_root=str(pins)) is False


def stray(mono, uid, pid, denied, comm, path):
    return k.STRAY_EV.pack(mono, uid, pid, denied, 0, comm.encode().ljust(16, b"\0"), path.encode().ljust(64, b"\0"))


def test_strays_are_read_and_grouped():
    evs = {0: stray(10 * 10 ** 9, 1501, 400, 0, "crond", "/home/ann/bin/sync.sh"),
           1: stray(11 * 10 ** 9, 1501, 401, 0, "crond", "/home/ann/bin/sync.sh"),
           2: stray(12 * 10 ** 9, 1733, 500, 1, "systemd", "/usr/bin/jupyter-lab")}
    out, seq, lost = k.read_strays(*ring(evs, 3), 0, "gpu03", now_wall=1000.0, now_mono=20.0)
    assert seq == 3 and lost == 0 and out[0]["ts"] == 990.0 and out[2]["denied"] is True
    assert out[0] == {"ts": 990.0, "node": "gpu03", "uid": 1501, "pid": 400, "denied": False, "by": "crond",
                      "file": "/home/ann/bin/sync.sh", "seq": 0}
    summ = k.summarise_strays(out)
    assert [(s["uid"], s["count"], s["denied"]) for s in summ] == [(1501, 2, 0), (1733, 1, 1)]
    assert k.read_strays(*ring(evs, 3), 3, "gpu03")[0] == []


def test_stray_loader_fills_allow_list_before_switching_on(tmp_path, monkeypatch):
    cg = tmp_path / "cg"
    sc = fake_cgroup_tree(cg)
    calls = []
    monkeypatch.setattr(k, "bpftool", lambda *a, **kw: calls.append(a) or "")
    monkeypatch.setattr(k, "lsm_bpf_active", lambda: (True, "ok"))
    k.load_strays("/obj", enforce=True, uid_min=500, allow_uids=[1200, 1201], cgroot=str(cg), pin_root=str(tmp_path / "p"))
    kinds = [os.path.basename(c[3]) if c[0] == "map" else c[1] for c in calls]
    assert kinds == ["loadall", "ww_stray_allow", "ww_stray_allow", "ww_stray_cfg"]
    cfg = k.STRAY_CFG.unpack(bytes(int(x, 16) for x in calls[-1][calls[-1].index("value") + 2:]))
    assert cfg == (os.stat(sc).st_ino, 2, 1, 500, 0)
    monkeypatch.setattr(k, "lsm_bpf_active", lambda: (False, "bpf is not in the active LSM list"))
    with pytest.raises(k.KernelError, match="not in the active LSM"):
        k.load_strays("/obj", cgroot=str(cg), pin_root=str(tmp_path / "q"))


def oom(mono, cgid, pid, uid, total, anon, filek, shmem, comm):
    return k.OOM_EV.pack(mono, cgid, pid, uid, total, anon, filek, shmem, comm.encode().ljust(16, b"\0"))


def test_oom_records_and_verdicts():
    GB = 1024 * 1024
    evs = {0: oom(5 * 10 ** 9, 31, 900, 1501, 70 * GB, 60 * GB, 1 * GB, 1 * GB, "python"),
           1: oom(6 * 10 ** 9, 31, 901, 1501, 70 * GB, 2 * GB, 1 * GB, 58 * GB, "python"),
           2: oom(7 * 10 ** 9, 32, 902, 1502, 90 * GB, 3 * GB, 50 * GB, 0, "reader"),
           3: oom(8 * 10 ** 9, 0, 903, 0, 40 * GB, 30 * GB, 0, 0, "mmfsd")}
    out, seq, _ = k.read_ooms(*ring(evs, 4), 0, "gpu05", {31: "8801", 32: "8802"}, now_wall=100.0, now_mono=10.0)
    assert [(e["job"], e["comm"], e["anon_mb"], e["shmem_mb"]) for e in out] == [
        ("8801", "python", 61440, 1024), ("8801", "python", 2048, 59392), ("8802", "reader", 3072, 0),
        (None, "mmfsd", 30720, 0)]
    assert "needs more memory" in out[0]["verdict"]
    assert "/dev/shm" in out[1]["verdict"] and "59392 MB" in out[1]["verdict"]
    assert "file-backed" in out[2]["verdict"]
    assert "the node ran out" in out[3]["verdict"]
    assert "No resident memory" in k.oom_verdict({"anon_mb": 0, "file_mb": 0, "shmem_mb": 0, "job": "1"})


def test_oom_layout_check(tmp_path):
    d = tmp_path / "events" / "oom" / "mark_victim"
    d.mkdir(parents=True)
    new = ("\tfield:int pid;\toffset:8;\tsize:4;\n\tfield:__data_loc char[] comm;\toffset:12;\tsize:4;\n"
           "\tfield:unsigned long total_vm;\toffset:16;\tsize:8;\n\tfield:unsigned long anon_rss;\toffset:24;\tsize:8;\n"
           "\tfield:unsigned long file_rss;\toffset:32;\tsize:8;\n\tfield:unsigned long shmem_rss;\toffset:40;\tsize:8;\n"
           "\tfield:uid_t uid;\toffset:48;\tsize:4;\n")
    (d / "format").write_text(new)
    assert k.oom_format_ok(str(tmp_path))[0] is True
    (d / "format").write_text("\tfield:int pid;\toffset:8;\tsize:4;\n")          # kernels before 6.8
    ok, why = k.oom_format_ok(str(tmp_path))
    assert not ok and "6.8" in why
    (d / "format").write_text(new.replace("offset:24", "offset:28"))
    assert "anon_rss at offset 28" in k.oom_format_ok(str(tmp_path))[1]


def test_agent_extras_writes_once_across_restarts(tmp_path, monkeypatch):
    sc = fake_cgroup_tree(tmp_path / "cg")
    cg41 = os.stat(sc / "job_41").st_ino
    pins = tmp_path / "pins"
    for obj, name in (("wwoom", "ww_oom_seq"), ("wwstray", "ww_stray_seq")):
        (pins / obj / "maps").mkdir(parents=True)
        (pins / obj / "maps" / name).write_text("")
    monkeypatch.setattr(k, "PIN_ROOT", str(pins))
    monkeypatch.setattr(k, "map_path", lambda obj, name, pin_root=None: os.path.join(str(pins), obj, "maps", name))
    oseq, olog = ring({0: oom(int(time.monotonic() * 1e9), cg41, 7, 1501, 100, 2 << 20, 0, 0, "train")}, 1)
    sseq, slog = ring({0: stray(int(time.monotonic() * 1e9), 1501, 8, 0, "crond", "/bin/x")}, 1)
    maps = {"ww_oom_seq": oseq, "ww_oom_log": olog, "ww_stray_seq": sseq, "ww_stray_log": slog}
    monkeypatch.setattr(k, "dump", lambda path: maps[os.path.basename(path)])
    ooms, strays = str(tmp_path / "o" / "ooms.jsonl"), str(tmp_path / "s" / "strays.jsonl")
    res = k.agent_extras({"scope": str(sc)}, ooms, strays, log=lambda *_: None)
    assert res["ooms"][0]["job"] == "41" and res["strays"][0]["file"] == "/bin/x"
    k.agent_extras({"scope": str(sc)}, ooms, strays, log=lambda *_: None)          # a fresh agent process
    assert len(open(ooms).readlines()) == 1 and len(open(strays).readlines()) == 1
    assert json.loads(open(ooms).readline())["verdict"].startswith("2048 MB of 2048 MB")


# -- energy -------------------------------------------------------------------
def rapl_tree(root, pkg0, pkg1, dram0, rng=262143328850):
    for zone, name, val in (("intel-rapl:0", "package-0", pkg0), ("intel-rapl:1", "package-1", pkg1),
                            ("intel-rapl:0/intel-rapl:0:0", "core", 1), ("intel-rapl:0/intel-rapl:0:1", "dram", dram0)):
        d = root / zone
        d.mkdir(parents=True, exist_ok=True)
        (d / "name").write_text(name + "\n")
        (d / "energy_uj").write_text(f"{val}\n")
        (d / "max_energy_range_uj").write_text(f"{rng}\n")


def test_rapl_reads_packages_and_dram_but_not_core(tmp_path):
    rapl_tree(tmp_path, 1_000_000, 2_000_000, 500_000)
    # subzones live inside their package directory on a real system; flatten for the glob
    os.rename(tmp_path / "intel-rapl:0" / "intel-rapl:0:0", tmp_path / "intel-rapl:0:0")
    os.rename(tmp_path / "intel-rapl:0" / "intel-rapl:0:1", tmp_path / "intel-rapl:0:1")
    z = en.read_rapl(str(tmp_path))
    assert set(z) == {"intel-rapl:0/package-0", "intel-rapl:1/package-1", "intel-rapl:0:1/dram"}
    later = {kk: (v[0] + 100_000_000, v[1]) for kk, v in z.items()}        # +100 J each over 10 s
    assert en.rapl_watts(z, later, 10.0) == 30.0
    wrapped = dict(later)
    wrapped["intel-rapl:0/package-0"] = (5_000_000, 100_000_000)            # counter wrapped at 100 J
    prev = dict(z)
    prev["intel-rapl:0/package-0"] = (95_000_000, 100_000_000)
    assert en.rapl_watts(prev, wrapped, 10.0) == pytest.approx(21.0)        # 10 J + 100 J + 100 J
    assert en.rapl_watts(z, later, 0) == 0.0


def test_cpu_time_and_pid_to_job(tmp_path):
    sc = fake_cgroup_tree(tmp_path / "cg")
    (tmp_path / "cg" / "cpu.stat").write_text("usage_usec 9000000\nuser_usec 1\n")
    (sc / "job_41" / "cpu.stat").write_text("usage_usec 6000000\n")
    jobs, node = en.read_cpu_usec(str(sc), str(tmp_path / "cg"))
    assert jobs == {"41": 6000000, "42": 0} and node == 9000000
    proc = tmp_path / "proc"
    (proc / "100").mkdir(parents=True)
    (proc / "100" / "cgroup").write_text("0::/system.slice/slurmstepd.scope/job_41/step_0/user/task_0\n")
    (proc / "200").mkdir()
    (proc / "200" / "cgroup").write_text("0::/system.slice/sshd.service\n")
    assert en.job_of_pid(100, str(proc)) == "41" and en.job_of_pid(200, str(proc)) is None
    assert en.job_of_pid(999, str(proc)) is None


def test_gpu_power_goes_to_the_job_on_the_card(tmp_path):
    proc = tmp_path / "proc"
    for pid, job in ((100, 41), (101, 41), (300, 42)):
        (proc / str(pid)).mkdir(parents=True)
        (proc / str(pid) / "cgroup").write_text(f"0::/system.slice/slurmstepd.scope/job_{job}/step_0/user\n")
    power = en.parse_gpu_power("GPU-aaa, 310.50\nGPU-bbb, 295.00\nGPU-ccc, 61.20\nGPU-ddd, [N/A]\n")
    apps = en.parse_gpu_apps("GPU-aaa, 100\nGPU-aaa, 101\nGPU-bbb, 100\nGPU-bbb, 300\n")
    assert power == {"GPU-aaa": 310.5, "GPU-bbb": 295.0, "GPU-ccc": 61.2}
    jobs, idle = en.gpu_watts_by_job(power, apps, str(proc))
    assert jobs == {"41": 310.5 + 147.5, "42": 147.5} and idle == 61.2


def test_attribution_keeps_system_power_off_the_jobs():
    res = en.attribute(cpu_watts=400.0, job_cpu_delta={"41": 6_000_000, "42": 2_000_000, "43": 0},
                       node_cpu_delta=10_000_000, gpu_jobs={"41": 600.0}, gpu_idle=60.0, overhead=1.0)
    rows = {r["job"]: r for r in res["jobs"]}
    assert rows["41"] == {"job": "41", "cpu_w": 240.0, "gpu_w": 600.0, "watts": 840.0}
    assert rows["42"]["watts"] == 80.0 and "43" not in rows
    assert res["node_w"] == 1060.0 and res["unattributed_w"] == 140.0       # 80 W system CPU + 60 W idle GPU
    scaled = en.attribute(400.0, {"41": 10_000_000}, 10_000_000, {}, 0.0, overhead=1.2)
    assert scaled["node_w"] == 480.0 and scaled["jobs"][0]["watts"] == 480.0
    assert en.attribute(100.0, {"41": 5}, 0, {}, 0.0)["jobs"] == []          # no CPU time elapsed: nothing to split


def test_step_node_files_and_governor_probe(tmp_path):
    z = {"intel-rapl:0/package-0": (0, 10 ** 12)}
    prev = {"ts": 100.0, "rapl": z, "jobs": {"41": 0}, "node": 0}
    cur = {"ts": 110.0, "rapl": {"intel-rapl:0/package-0": (3_000_000_000, 10 ** 12)},
           "jobs": {"41": 8_000_000, "55": 999}, "node": 10_000_000}
    res = en.step(prev, cur, ({}, {}))
    assert res["node_w"] == 300.0 and res["jobs"][0] == {"job": "41", "cpu_w": 240.0, "gpu_w": 0.0, "watts": 240.0}
    assert all(r["job"] != "55" for r in res["jobs"])                       # first sight of a job: no delta yet
    d = str(tmp_path)
    now = time.time()
    en.write_node_power(d, res, node="gpu01", now=now)
    en.write_node_power(d, res, node="gpu02", now=now)
    en.write_node_power(d, res, node="gpu03", now=now - 900)
    c = en.cluster_power(d)
    assert (c["fresh"], c["stale"]) == (2, 1) and c["kw"] == 0.6 and c["jobs"][0]["watts"] == 480.0
    assert en.probe_jobpower({"dir": d}, {}) == 0.6
    assert en.probe_jobpower({"dir": d, "expect_nodes": 4}, {}) == 1.2       # silent nodes are not a saving
    with pytest.raises(RuntimeError, match="only 2 node"):
        en.probe_jobpower({"dir": d, "min_nodes": 3}, {})
    budget = {"name": "power", "license": "power_kw", "total": 800, "probe": {"type": "jobpower", "dir": d},
              "levels": [{"above": 0, "allow": 800}, {"above": 0.5, "allow": 500}]}
    dec = governor.run_once({"budgets": [budget]}, {}, apply=False, log=lambda *_: None)[0]
    assert dec["allowed"] == 500
