from wwslurm import fingerprint as fp

SCRIPT = """#!/bin/bash
#SBATCH --time=08:00:00
#SBATCH --mem=64G
# train the model
module load cuda
srun python train.py --lr 0.001 --epochs 90
"""


def test_fingerprint_ignores_directives_and_comments():
    other = SCRIPT.replace("08:00:00", "02:00:00").replace("# train the model", "# same job, new comment")
    assert fp.fingerprints(SCRIPT, "alice") == fp.fingerprints(other, "alice")
    sweep = SCRIPT.replace("0.001", "0.01")
    assert fp.fingerprints(SCRIPT, "alice")[0] != fp.fingerprints(sweep, "alice")[0]
    assert fp.fingerprints(SCRIPT, "alice")[1] == fp.fingerprints(sweep, "alice")[1]
    assert fp.fingerprints(SCRIPT, "alice") != fp.fingerprints(SCRIPT, "bob")
    assert fp.requested(SCRIPT) == {"time": 8 * 3600, "mem_mb": 65536}


SACCT = """\
101|train|alice|COMPLETED|3600|480|64Gn||8|06:40:00|1|0:0|2026-12-01T10:00:00
101.batch|batch||COMPLETED|3600|||20480M|8|06:40:00|1|0:0|2026-12-01T10:00:00
101.0|python||COMPLETED|3590|||21504000K|8|06:39:00|1|0:0|2026-12-01T10:00:00
102|train|alice|OUT_OF_MEMORY|840|480|16Gn||8|00:50:00|1|0:125|2026-12-02T10:00:00
102.batch|batch||OUT_OF_MEMORY|840|||16G|8|00:50:00|1|0:125|2026-12-02T10:00:00
103|train|alice|CANCELLED by 1000|100|480|4Gc||8|00:01:00|2|0:0|2026-12-03T10:00:00
"""


def test_parse_sacct_folds_steps():
    runs = {r["job_id"]: r for r in fp.parse_sacct(SACCT)}
    assert runs["101"]["max_rss_mb"] == 21000 and runs["101"]["req_mem_mb"] == 65536
    assert runs["101"]["elapsed"] == 3600 and runs["101"]["timelimit"] == 480 * 60
    assert runs["101"]["cpu_seconds"] == 24000
    assert runs["102"]["state"] == "OUT_OF_MEMORY" and runs["103"]["state"] == "CANCELLED"
    assert runs["103"]["req_mem_mb"] == 4096 * 8


def _run(i, state="COMPLETED", elapsed=3600, rss=20000, req=65536, day=1):
    return {"job_id": str(i), "user": "alice", "name": "train", "state": state, "elapsed": elapsed,
            "timelimit": 28800, "req_mem_mb": req, "max_rss_mb": rss, "req_cpus": 8, "cpu_seconds": elapsed * 7.5,
            "nodes": 1, "exit_code": "0:0", "end_ts": f"2026-12-{day:02d}T10:00:00"}


def test_advice_needs_history_then_sizes_from_it():
    h = fp.History(":memory:")
    key = fp.fingerprints(SCRIPT, "alice")
    assert fp.advise(*reversed(h.lookup(*key)))["runs"] == 0
    h.add(_run(1), SCRIPT)
    h.add(_run(2, elapsed=3700, day=2), SCRIPT)
    match, runs = h.lookup(*key)
    adv = fp.advise(runs, match)
    assert match == "exact" and adv["suggest"] == {} and "need 3" in adv["lines"][-1]
    h.add(_run(3, elapsed=4000, rss=22000, day=3), SCRIPT)
    match, runs = h.lookup(*key)
    adv = fp.advise(runs, match, fp.requested(SCRIPT))
    assert 4000 < adv["suggest"]["time"] <= 4000 * 1.3 and adv["suggest"]["time"] % 300 == 0
    assert adv["suggest"]["mem_mb"] == 26624      # 22000 * 1.2 rounded up to 256 MB
    assert "you asked for 08:00:00" in "\n".join(adv["lines"])


def test_advice_warns_on_repeat_failures_and_respects_oom_floor():
    h = fp.History(":memory:")
    for i in range(1, 4):
        h.add(_run(i, rss=10000, req=16384, day=i), SCRIPT)
    h.add(_run(4, "OUT_OF_MEMORY", elapsed=840, rss=16000, req=16384, day=4), SCRIPT)
    h.add(_run(5, "OUT_OF_MEMORY", elapsed=860, rss=16000, req=16384, day=5), SCRIPT)
    match, runs = h.lookup(*fp.fingerprints(SCRIPT, "alice"))
    adv = fp.advise(runs, match)
    assert any("ran out of memory" in w and "14 min" in w for w in adv["warnings"])
    assert adv["suggest"]["mem_mb"] > 16384, "never suggest a request that already failed"


def test_sweep_matches_loosely_and_shrink_proposal():
    h = fp.History(":memory:")
    for i in range(1, 7):
        h.add(_run(i, rss=20000, day=i), SCRIPT)
    match, runs = h.lookup(*fp.fingerprints(SCRIPT.replace("0.001", "0.5"), "alice"))
    assert match == "similar" and len(runs) == 6
    running = [{"id": 900, "user": "alice", "name": "train", "mem_mb": 128000, "nodes": 1}]
    out = fp.shrink_commands(running, h, {"900": SCRIPT})
    assert out[0]["command"] == ["scontrol", "update", "job=900", "MinMemoryNode=25088"]
    assert fp.shrink_commands([dict(running[0], mem_mb=26000)], h, {"900": SCRIPT}) == []
