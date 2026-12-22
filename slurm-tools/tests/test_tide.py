import json

from conftest import NOW, job, make_state, node
from wwslurm import tide

CFG = {"partition": "gpu", "pool": 8, "slurm_min": 2, "inference_min": 1, "inference_max": 4, "headroom": 1,
       "step": 2, "cooldown": 600, "nodeset": "gpu", "inference_deployment": "llm"}


def cluster(busy, pending_nodes=0, total=8):
    nodes = [node(f"gpu{i:02d}", alloc_cpus=8 if i <= busy else 0, alloc_gpus=4 if i <= busy else 0)
             for i in range(1, total + 1)]
    jobs = [job(100 + i, nodes=1, gpus=4, reason="Resources") for i in range(pending_nodes)]
    jobs.append(job(999, nodes=4, gpus=16, hold=True, prio=0, reason="JobHeldUser"))
    return make_state(nodes, jobs)


def test_demand_ignores_held_jobs_and_down_nodes():
    st = cluster(busy=3, pending_nodes=2)
    st["nodes"]["gpu08"]["state"] = "DOWN"
    assert tide.demand(st, "gpu") == {"nodes": 8, "usable": 7, "idle": 4, "busy": 3, "pending_nodes": 2}


def test_lends_idle_nodes_slowly_and_takes_them_back_at_once():
    memo = {"slurm_nodes": 7}
    d = tide.demand(cluster(busy=2, total=7), "gpu")
    dec = tide.decide(d, CFG, memo, now=NOW)
    assert dec["slurm_nodes"] == 5 and dec["inference_replicas"] == 3          # one step of 2
    assert tide.decide(d, CFG, memo, now=NOW + 60)["reason"].startswith("cooling down")
    dec = tide.decide(tide.demand(cluster(busy=2, total=5), "gpu"), CFG, memo, now=NOW + 700)
    assert dec["slurm_nodes"] == 4 and dec["inference_replicas"] == 4          # inference_max reached
    dec = tide.decide(tide.demand(cluster(busy=4, pending_nodes=3, total=4), "gpu"), CFG, memo, now=NOW + 710)
    assert dec["slurm_nodes"] == 6 and dec["changed"]                          # no cooldown on the way back
    dec = tide.decide(tide.demand(cluster(busy=6, pending_nodes=9, total=6), "gpu"), CFG, memo, now=NOW + 720)
    assert dec["slurm_nodes"] == 7 and dec["inference_replicas"] == 1          # never below inference_min


def test_never_releases_busy_nodes():
    memo = {"slurm_nodes": 8}
    st = cluster(busy=8)
    for j in list(st["jobs"]):
        st["jobs"].pop(j)
    d = tide.demand(st, "gpu")
    d["busy"] = 3          # the queue says fewer nodes are needed, but none are idle
    dec = tide.decide(d, CFG, memo, now=NOW)
    assert dec["slurm_nodes"] == 8 and dec["reason"] == "no idle Slurm nodes to release"


def test_command_order_frees_before_it_claims():
    grow = tide.kubectl_commands({"slurm_nodes": 6, "inference_replicas": 2, "was": 4}, CFG)
    assert "deployment/llm" in grow[0] and "nodesets.slinky.slurm.net/gpu" in grow[1]
    shrink = tide.kubectl_commands({"slurm_nodes": 4, "inference_replicas": 4, "was": 6}, CFG)
    assert "nodesets.slinky.slurm.net/gpu" in shrink[0] and shrink[0][-1] == "--replicas=4"


def test_unified_workload_table():
    pods = json.dumps({"items": [
        {"metadata": {"namespace": "serve", "name": "llm-1", "ownerReferences": [{"kind": "ReplicaSet"}]},
         "spec": {"nodeName": "k8s-gpu03", "containers": [{"resources": {"limits": {"nvidia.com/gpu": "4"}}}]},
         "status": {"phase": "Running"}},
        {"metadata": {"namespace": "kube-system", "name": "dns"}, "spec": {"nodeName": "k8s-gpu03",
                                                                          "containers": [{}]}, "status": {}}]})
    st = make_state([node("gpu01"), node("gpu03")],
                    [job(5, "RUNNING", nodes=1, gpus=4, node_list=["gpu01"], start=NOW, user="dana")])
    rows = tide.workloads(st, tide.pods_by_node(pods), {"gpu01": "k8s-gpu01"})
    assert [(r["node"], r["kind"], r["gpus"]) for r in rows] == [("k8s-gpu01", "slurm", 4), ("k8s-gpu03", "pod", 4)]
