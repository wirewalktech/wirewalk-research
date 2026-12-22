import copy

from conftest import NOW, job, make_state, node
from wwslurm import trust
from wwslurm.store import Store


def test_record_replay_and_history(tmp_path, four_gpu_nodes):
    store = Store(str(tmp_path / "e.db"))
    s1 = make_state(four_gpu_nodes, [job(1, reason="Priority")], ts=NOW)
    assert store.record(s1) > 0
    assert store.record(dict(s1, ts=NOW + 15)) == 0, "an unchanged cluster writes nothing"

    s2 = copy.deepcopy(s1)
    s2["ts"] = NOW + 30
    s2["jobs"]["1"].update(state="RUNNING", reason="None", node_list=["gpu01"], start=NOW + 30)
    s2["nodes"]["gpu02"].update(state_flags=["DRAIN"], reason="bad dimm")
    s2["jobs"]["2"] = job(2)
    store.record(s2)

    s3 = copy.deepcopy(s2)
    s3["ts"] = NOW + 60
    del s3["jobs"]["1"]
    s3["nodes"]["gpu03"]["state"] = "DOWN"
    store.record(s3)

    assert store.state_at(NOW + 20)["jobs"]["1"]["state"] == "PENDING"
    then = store.state_at(NOW + 45)
    assert then["jobs"]["1"]["state"] == "RUNNING" and set(then["jobs"]) == {"1", "2"}
    assert then["nodes"]["gpu02"]["reason"] == "bad dimm"
    assert set(store.state_at(NOW + 61)["jobs"]) == {"2"}
    assert store.last_version("jobs", "1")["state"] == "RUNNING"

    fields = [(f, o, n) for _, f, o, n in store.history("jobs", "1")]
    assert ("state", "PENDING", "RUNNING") in fields and fields[-1][0] == "_gone"

    # a new process picks up from the database, not from memory
    again = Store(str(tmp_path / "e.db"))
    assert again.record(dict(s3, ts=NOW + 75)) == 0
    assert again.span()[2] == 5

    faults = trust.events_from_store(again)
    assert {(e["node"], e["kind"]) for e in faults} == {("gpu02", "drained"), ("gpu03", "went_down")}


def test_node_fail_is_charged_to_the_jobs_nodes(tmp_path, four_gpu_nodes):
    store = Store(str(tmp_path / "e.db"))
    s1 = make_state(four_gpu_nodes, [job(7, "RUNNING", nodes=2, node_list=["gpu01", "gpu02"], start=NOW)])
    store.record(s1)
    s2 = copy.deepcopy(s1)
    s2["ts"] = NOW + 100
    s2["jobs"]["7"]["state"] = "NODE_FAIL"
    store.record(s2)
    ev = [e for e in trust.events_from_store(store) if e["kind"] == "node_fail"]
    assert {e["node"] for e in ev} == {"gpu01", "gpu02"}


def test_prune_keeps_a_baseline(tmp_path, four_gpu_nodes):
    store = Store(str(tmp_path / "e.db"))
    s1 = make_state(four_gpu_nodes, [job(1)], ts=NOW)
    store.record(s1)
    s2 = copy.deepcopy(s1)
    s2["ts"] = NOW + 1000
    s2["jobs"]["1"]["priority"] = 5
    store.record(s2)
    store.prune(NOW + 500)
    assert len(store.state_at(NOW + 600)["nodes"]) == 4
    assert store.state_at(NOW + 1001)["jobs"]["1"]["priority"] == 5
