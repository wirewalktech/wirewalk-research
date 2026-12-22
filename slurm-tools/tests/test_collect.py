"""The collector against JSON captured from a real Slurm 25.11 controller."""
import os

from wwslurm.collect import load_snapshot, num
from wwslurm.planner import plan

DATA = os.path.join(os.path.dirname(__file__), "data", "scontrol-25.11.json")


def test_num_unwraps_slurm_values():
    assert num({"set": True, "infinite": False, "number": 5}) == 5
    assert num({"set": False, "infinite": False, "number": 0}, 9) == 9
    assert num({"set": False, "infinite": True, "number": 0}) == float("inf")
    assert num(7) == 7


def test_real_capture_normalises():
    st = load_snapshot(DATA)
    assert set(st["nodes"]) == {f"cpu0{i}" for i in range(1, 5)} | {f"gpu0{i}" for i in range(1, 5)}
    assert st["nodes"]["gpu01"]["gpus"] == 4 and st["nodes"]["gpu01"]["cpus"] == 32
    assert st["partitions"]["gpu"]["nodes"] == ["gpu01", "gpu02", "gpu03", "gpu04"]
    assert st["partitions"]["gpu"]["max_time"] == 2 * 86400
    j1, j2 = st["jobs"]["1"], st["jobs"]["2"]
    assert j1["state"] == "RUNNING" and j1["node_list"] and j1["nodes"] == 2
    assert j1["gpus"] == 8, "GPUs must be found even when TRES strings omit gres/gpu"
    assert j1["licenses"] == {"power_kw": 5}
    assert j2["licenses"] == {"power_kw": 2, "io_gpfs0": 10}
    assert st["jobs"]["6"]["reason"] == "Dependency" and "afterok:1" in st["jobs"]["6"]["dependency"]
    assert st["jobs"]["8"]["hold"] is True
    assert st["licenses"]["io_gpfs0"]["total"] == 100


def test_real_capture_plans():
    st = load_snapshot(DATA)
    p = plan(st)
    assert "8" in p.unplanned and p.unplanned["8"] == "held"
    # job 6 runs after job 1 ends; job 7 needs all four GPU nodes
    assert p.placed["6"].start >= p.placed["1"].end
    assert len(p.placed["7"].nodes) == 4
    assert p.placed["7"].start >= p.placed["6"].end


def test_plan_agrees_with_slurm_backfill_estimate():
    """Slurm's backfill gives no reservation to jobs still waiting on a dependency,
    so compare with job 6 (afterok:1) taken out: the two forecasts must then agree."""
    st = load_snapshot(DATA)
    slurm_estimate = st["jobs"]["7"]["start"]
    assert slurm_estimate, "capture should include Slurm's own start estimate for job 7"
    del st["jobs"]["6"]
    p = plan(st)
    assert abs(p.placed["7"].start - slurm_estimate) <= 60
