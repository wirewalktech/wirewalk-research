from conftest import NOW, node
from wwslurm import trust

DAY = 86400


def test_log_classification():
    c = trust.classify_log_line
    assert c("kernel: NVRM: Xid (PCI:0000:3b:00): 79, pid=1, GPU has fallen off the bus.") == "xid_fatal"
    assert c("kernel: NVRM: Xid (PCI:0000:3b:00): 63, Row remapping event") == "xid_memory"
    assert c("kernel: NVRM: Xid (PCI:0000:3b:00): 31, pid=9, MMU Fault") == "xid_other"
    assert c("kernel: EDAC MC0: 1 CE memory read error on CPU_SrcID#0") == "ecc_corrected"
    assert c("kernel: EDAC MC0: 1 UE memory read error") == "ecc_uncorrected"
    assert c("kernel: mlx5_core 0000:5e:00.0 ib0: Link down") == "link_flap"
    assert c("kernel: CPU3: Core temperature above threshold, cpu clock throttled") == "thermal"
    assert c("sshd[1]: Accepted publickey") is None


def test_score_decays_with_half_life():
    fresh = trust.score([{"ts": NOW, "node": "a", "kind": "xid_fatal"}], now=NOW)["a"]
    old = trust.score([{"ts": NOW - 14 * DAY, "node": "a", "kind": "xid_fatal"}], now=NOW)["a"]
    assert fresh["penalty"] == 40 and old["penalty"] == 20
    assert fresh["score"] < old["score"] < 100
    assert fresh["tier"] == "ww_probation" and old["tier"] == "ww_probation"
    many = trust.score([{"ts": NOW, "node": "a", "kind": "xid_fatal"}] * 3, now=NOW)["a"]
    assert many["tier"] == "ww_suspect"
    minor = trust.score([{"ts": NOW, "node": "a", "kind": "ecc_corrected"}], now=NOW)["a"]
    assert minor["tier"] == "ww_trusted"


def test_days_until_recovery_matches_the_score():
    s = trust.score([{"ts": NOW, "node": "a", "kind": "xid_fatal"}] * 2, now=NOW)["a"]
    days = trust.days_until(s["penalty"], 80)
    later = trust.score([{"ts": NOW, "node": "a", "kind": "xid_fatal"}] * 2, now=NOW + days * DAY + 60)["a"]
    assert later["score"] >= 80 and trust.days_until(1, 80) == 0


def test_commands_merge_features_and_set_weight():
    nodes = {"gpu01": node("gpu01", feats=("a100", "ww_trusted")), "gpu02": node("gpu02", feats=("a100",)),
             "gpu03": node("gpu03", feats=("a100", "ww_trusted"), weight=1)}
    scores = {"gpu01": {"tier": "ww_suspect"}}
    cmds = {c[2]: c[3:] for c in trust.commands(scores, nodes)}
    assert cmds["NodeName=gpu01"] == ["AvailableFeatures=a100,ww_suspect", "ActiveFeatures=a100,ww_suspect",
                                      "Weight=5001"]
    assert cmds["NodeName=gpu02"] == ["AvailableFeatures=a100,ww_trusted", "ActiveFeatures=a100,ww_trusted"]
    assert "NodeName=gpu03" not in cmds, "a node already in the right state gets no command"
