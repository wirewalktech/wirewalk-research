from conftest import NOW, job, make_state, node
from wwslurm.explain import explain, reason_text

H = 3600


def text(res):
    return "\n".join(res["lines"])


def test_resources_wait_names_the_job_holding_the_nodes(four_gpu_nodes):
    names = [n["name"] for n in four_gpu_nodes]
    st = make_state(four_gpu_nodes, [
        job(1, "RUNNING", nodes=4, gpus=16, node_list=names, start=NOW - H, limit=3 * H, user="bob"),
        job(2, nodes=2, gpus=8, reason="Resources")])
    res = explain(st, 2)
    assert res["predicted_start"] == NOW + 2 * H
    assert "job:1" in res["waiting_on"]
    assert "job 1 (bob, running" in text(res)
    assert "Priority is not the cause" in text(res)


def test_priority_wait_lists_jobs_ahead(four_gpu_nodes):
    names = [n["name"] for n in four_gpu_nodes]
    st = make_state(four_gpu_nodes, [
        job(1, "RUNNING", nodes=3, gpus=12, node_list=names[:3], start=NOW, limit=2 * H),
        job(2, nodes=4, gpus=16, prio=500, limit=4 * H, user="carol"),
        job(3, nodes=1, gpus=4, prio=10, limit=3 * H)])
    res = explain(st, 3)
    assert res["start_if_first"] == NOW
    assert res["ahead"] == ["2"]
    assert "higher-priority job(s)" in text(res) and "carol" in text(res)


def test_out_of_service_nodes_are_counted_with_reasons(four_gpu_nodes):
    four_gpu_nodes[0].update(state="IDLE", state_flags=["DRAIN"], reason="xid 79")
    four_gpu_nodes[1].update(state="DOWN", reason="power supply")
    st = make_state(four_gpu_nodes, [job(1, nodes=3, gpus=12, reason="Resources")])
    res = explain(st, 1)
    t = text(res)
    assert "IDLE+DRAIN (xid 79): gpu01" in t and "DOWN (power supply): gpu02" in t
    assert "Only 2 node(s) can ever hold this job and it needs 3" in t
    assert res["predicted_start"] is None


def test_shape_and_feature_mismatch():
    nodes = [node("gpu01", gpus=2), node("gpu02", gpus=8, feats=("h100",))]
    res = explain(make_state(nodes, [job(1, gpus=4, features="a100")]), 1)
    assert res["census"]["wrong_shape"] == ["gpu01"] and res["census"]["missing_feature"] == ["gpu02"]


def test_limit_reasons_and_running_and_missing(four_gpu_nodes):
    st = make_state(four_gpu_nodes, [
        job(1, "RUNNING", gpus=4, node_list=["gpu01"], start=NOW - 60, limit=H),
        job(2, gpus=4, reason="QOSMaxGRESPerUser"), job(3, hold=True, prio=0, reason="JobHeldUser")])
    t = text(explain(st, 2))
    assert "per-user limit on QOS normal" in t and "1 job(s), 1 CPU(s), 4 GPU(s)" in t
    assert "scontrol release 3" in text(explain(st, 3)) and "held" in text(explain(st, 3))
    assert "It is on gpu01" in text(explain(st, 1))
    assert explain(st, 99)["found"] is False
    assert "Slurm reports reason" in reason_text({"reason": "SomethingNew"})
