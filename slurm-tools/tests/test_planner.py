from conftest import NOW, job, make_state, node
from wwslurm.planner import apply_scenario, compare, features_ok, plan

H = 3600


def test_job_starts_now_on_idle_nodes(four_gpu_nodes):
    p = plan(make_state(four_gpu_nodes, [job(1, nodes=2, gpus=8)]))
    assert p.placed["1"].start == NOW and len(p.placed["1"].nodes) == 2


def test_waits_for_running_job_to_hit_its_limit(four_gpu_nodes):
    jobs = [job(1, "RUNNING", nodes=4, gpus=16, node_list=[n["name"] for n in four_gpu_nodes], start=NOW - H,
                limit=3 * H),
            job(2, nodes=1, gpus=4)]
    p = plan(make_state(four_gpu_nodes, jobs))
    assert p.placed["2"].start == NOW + 2 * H


def test_backfill_does_not_delay_higher_priority(four_gpu_nodes):
    names = [n["name"] for n in four_gpu_nodes]
    jobs = [job(1, "RUNNING", nodes=3, gpus=12, node_list=names[:3], start=NOW, limit=2 * H),
            job(2, nodes=4, gpus=16, prio=500, limit=H),        # needs everything: starts at +2h
            job(3, nodes=1, gpus=4, prio=100, limit=H),         # fits the idle node until +2h: backfills now
            job(4, nodes=1, gpus=4, prio=90, limit=3 * H)]      # too long to backfill: after job 2
    p = plan(make_state(four_gpu_nodes, jobs))
    assert p.placed["2"].start == NOW + 2 * H
    assert p.placed["3"].start == NOW
    assert p.placed["4"].start == NOW + 3 * H


def test_shared_node_gpu_packing():
    n = [node("gpu01")]
    jobs = [job(1, "RUNNING", gpus=2, cpus=4, node_list=["gpu01"], start=NOW, limit=H),
            job(2, gpus=2, cpus=4), job(3, gpus=2, cpus=4)]
    p = plan(make_state(n, jobs))
    assert p.placed["2"].start == NOW
    assert p.placed["3"].start == NOW + H


def test_drained_and_down_nodes_are_never_used(four_gpu_nodes):
    four_gpu_nodes[0]["state_flags"] = ["DRAIN"]
    four_gpu_nodes[1]["state"] = "DOWN"
    p = plan(make_state(four_gpu_nodes, [job(1, nodes=3, gpus=12)]))
    assert "1" in p.unplanned
    p = plan(make_state(four_gpu_nodes, [job(1, nodes=2, gpus=8)]))
    assert set(p.placed["1"].nodes) == {"gpu03", "gpu04"}


def test_features_and_partitions():
    nodes = [node("a1", feats=("a100",)), node("h1", feats=("h100", "nvlink")), node("c1", gpus=0, parts=("cpu",))]
    st = make_state(nodes, [job(1, gpus=4, features="h100&nvlink"), job(2, gpus=0, part="cpu"),
                            job(3, gpus=4, features="v100")])
    p = plan(st)
    assert p.placed["1"].nodes == ["h1"] and p.placed["2"].nodes == ["c1"] and "3" in p.unplanned
    assert features_ok("a|b", {"b"}) and not features_ok("a&b", {"b"}) and features_ok("", set())


def test_reservation_blocks_unless_job_uses_it(four_gpu_nodes):
    resv = {"maint": {"name": "maint", "start": NOW + H, "end": NOW + 5 * H, "nodes": ["gpu01", "gpu02", "gpu03", "gpu04"],
                      "flags": ["MAINT"], "users": [], "accounts": [], "licenses": {}, "partition": ""}}
    jobs = [job(1, limit=30 * 60), job(2, limit=2 * H), job(3, limit=2 * H, reservation="maint")]
    p = plan(make_state(four_gpu_nodes, jobs, reservations=resv))
    assert p.placed["1"].start == NOW             # ends before the window
    assert p.placed["2"].start == NOW + 5 * H     # would run into it
    assert p.placed["3"].start == NOW + H         # runs inside its own reservation


def test_licenses_gate_start(four_gpu_nodes):
    lic = {"io": {"name": "io", "total": 10, "used": 8, "reserved": 0, "free": 2}}
    jobs = [job(1, "RUNNING", node_list=["gpu01"], start=NOW, limit=H, licenses={"io": 8}),
            job(2, licenses={"io": 5}), job(3, licenses={"io": 2})]
    p = plan(make_state(four_gpu_nodes, jobs, licenses=lic))
    assert p.placed["2"].start == NOW + H and p.placed["3"].start == NOW


def test_dependency_hold_and_begin_time(four_gpu_nodes):
    jobs = [job(1, limit=H, prio=10), job(2, dependency="afterok:1(unfulfilled)", reason="Dependency", prio=900),
            job(3, hold=True, prio=0), job(4, eligible=NOW + 7200, reason="BeginTime")]
    p = plan(make_state(four_gpu_nodes, jobs))
    assert p.unplanned["2"].startswith("depends on job 1")  # planned before its dependency by priority
    jobs[1]["priority"] = 5
    p = plan(make_state(four_gpu_nodes, jobs))
    assert p.placed["2"].start == NOW + H
    assert p.unplanned["3"] == "held"
    assert p.placed["4"].start == NOW + 7200


def test_whatif_drain_window_delays_and_reports_conflict(four_gpu_nodes):
    names = [n["name"] for n in four_gpu_nodes]
    jobs = [job(1, "RUNNING", nodes=2, gpus=8, node_list=names[:2], start=NOW - H, limit=4 * H),
            job(2, nodes=2, gpus=8, limit=6 * H), job(3, nodes=2, gpus=8, limit=H, prio=50)]
    st = make_state(four_gpu_nodes, jobs)
    base = plan(st)
    sc = {"drain": [{"nodes": "gpu[01-04]", "from": NOW + 2 * H, "until": NOW + 4 * H}]}
    alt = plan(apply_scenario(st, sc))
    res = compare(base, alt)
    assert base.placed["2"].start == NOW
    assert alt.placed["2"].start == NOW + 4 * H          # cannot finish before the window
    assert alt.placed["3"].start == NOW                  # short job backfills ahead of the window
    assert res["delayed"] == 1 and res["max_delay"] == 4 * H
    assert res["running_conflicts"] and res["running_conflicts"][0]["id"] == "1"
    assert st["reservations"] == {}                      # scenario never mutates the input


def test_whatif_submit_cancel_add_nodes(four_gpu_nodes):
    names = [n["name"] for n in four_gpu_nodes]
    jobs = [job(1, "RUNNING", nodes=4, gpus=16, node_list=names, start=NOW, limit=2 * H),
            job(2, nodes=4, gpus=16, limit=H)]
    st = make_state(four_gpu_nodes, jobs)
    base = plan(st)
    top = plan(apply_scenario(st, {"submit": [{"partition": "gpu", "nodes": "4", "gpus": "16", "time": "3h",
                                               "priority": "top"}]}))
    res = compare(base, top)
    assert res["new_jobs"]["new1"] == NOW + 2 * H and res["jobs"][0]["delta"] == 3 * H
    last = plan(apply_scenario(st, {"submit": [{"partition": "gpu", "nodes": "1", "time": "1h"}]}))
    assert compare(base, last)["delayed"] == 0
    more = plan(apply_scenario(st, {"add_nodes": [{"names": "gpu[05-08]", "like": "gpu01"}]}))
    assert more.placed["2"].start == NOW
    gone = plan(apply_scenario(st, {"cancel": ["1"]}))
    assert gone.placed["2"].start == NOW


def test_depth_limit(four_gpu_nodes):
    p = plan(make_state(four_gpu_nodes, [job(i, prio=100 - i) for i in range(1, 11)]), depth=3)
    assert len(p.order) == 3 and len(p.unplanned) == 7
