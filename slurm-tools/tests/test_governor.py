import time
from datetime import datetime

from wwslurm import governor as g

B = {"name": "io", "license": "io_gpfs0", "total": 100, "calm": 2,
     "levels": [{"above": 0, "allow": 100}, {"above": 50, "allow": 60}, {"above": 200, "allow": 20}]}


def test_levels():
    assert g.allowed_for(10, B) == 100 and g.allowed_for(50, B) == 60 and g.allowed_for(999, B) == 20
    assert g.allowed_for(650, {"total": 800, "direct": True}) == 650
    assert g.allowed_for(9999, {"total": 800, "direct": True}) == 800


def test_tighten_at_once_loosen_after_calm():
    memo = {}
    assert g.step(B, 300, memo)["allowed"] == 20            # tighten immediately
    assert g.step(B, 10, memo)["allowed"] == 20             # one good sample is not enough
    assert g.step(B, 300, memo)["allowed"] == 20            # relapse resets the count
    assert g.step(B, 10, memo)["allowed"] == 20
    d = g.step(B, 10, memo)
    assert d["allowed"] == 100 and d["withhold"] == 0       # two calm samples in a row


def test_ramp_limits_how_fast_it_reopens():
    memo = {}
    b = dict(B, ramp=30, calm=1)
    g.step(b, 300, memo)
    assert [g.step(b, 0, memo)["allowed"] for _ in range(3)] == [50, 80, 100]


def test_reservation_commands():
    assert g.reservation_commands("io", 0, False) == []
    assert g.reservation_commands("io", 0, True) == [["scontrol", "delete", "ReservationName=wwgov_io"]]
    create = g.reservation_commands("io", 40, False)[0]
    assert "Flags=LICENSE_ONLY" in create and "Licenses=io:40" in create
    assert g.reservation_commands("io", 70, True)[0][-1] == "Licenses=io:70"


def test_dry_run_tracks_state_without_scontrol(tmp_path):
    f = tmp_path / "load"
    f.write_text("300\n")
    cfg = {"budgets": [dict(B, probe={"type": "file", "file": str(f)})]}
    memos, log = {}, []
    d = g.run_once(cfg, memos, apply=False, log=log.append)[0]
    assert d["withhold"] == 80 and d["commands"][0].startswith("scontrol create reservation")
    d = g.run_once(cfg, memos, apply=False, log=log.append)[0]
    assert d["commands"] == [], "no command when nothing changed"


def test_broken_probe_holds_position(tmp_path):
    cfg = {"budgets": [dict(B, probe={"type": "file", "file": str(tmp_path / "missing")})]}
    log = []
    assert g.run_once(cfg, {}, apply=False, log=log.append) == []
    assert "probe failed" in log[0]


def test_latency_probe_measures_a_real_write(tmp_path):
    ms = g.probe_latency({"path": str(tmp_path), "bytes": 4096, "repeat": 2}, {})
    assert 0 < ms < 5000 and list(tmp_path.iterdir()) == []


def test_mmpmon_parse_and_rate():
    line = ("_fs_io_s_ _n_ 10.0.0.5 _nn_ sn01 _rc_ 0 _t_ {t} _tu_ 0 _cl_ demo.cluster _fs_ gpfs0 _d_ 8 "
            "_br_ {br} _bw_ {bw} _oc_ 5 _cc_ 4 _rdc_ 100 _wc_ 200 _dir_ 3 _iu_ 9")
    a = g.parse_mmpmon_fs_io_s(line.format(t=1000, br=0, bw=0))
    assert a["gpfs0"]["t"] == 1000 and a["gpfs0"]["wc"] == 200
    memo = {}
    cfg = {"filesystem": "gpfs0", "command": "echo '" + line.format(t=1000, br=10 ** 9, bw=10 ** 9) + "'"}
    assert g.probe_mmpmon(cfg, memo) == 0.0
    cfg["command"] = "echo '" + line.format(t=1010, br=6 * 10 ** 9, bw=6 * 10 ** 9) + "'"
    assert g.probe_mmpmon(cfg, memo) == 1000.0   # 10 GB in 10 s


def test_power_schedule(tmp_path):
    f = tmp_path / "cap.csv"
    f.write_text("day,hour,value\n*,*,800\nmon|tue|wed|thu|fri,14-18,500\nsat,*,900\n")
    at = lambda y, m, d, h: time.mktime(datetime(y, m, d, h).timetuple())
    assert g.probe_schedule({"file": str(f)}, {}, at(2026, 12, 22, 15)) == 500   # Tuesday afternoon
    assert g.probe_schedule({"file": str(f)}, {}, at(2026, 12, 22, 3)) == 800
    assert g.probe_schedule({"file": str(f)}, {}, at(2026, 12, 26, 15)) == 900   # Saturday
