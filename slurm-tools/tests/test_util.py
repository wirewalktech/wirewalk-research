from wwslurm.util import (compress_hostlist, expand_hostlist, fmt_dur, parse_duration, parse_gres_gpus,
                          parse_tres, parse_when)


def test_hostlist_round_trip():
    names = expand_hostlist("gpu[01-03,07],login1,c[1-2]n[1-2]")
    assert names == ["gpu01", "gpu02", "gpu03", "gpu07", "login1", "c1n1", "c1n2", "c2n1", "c2n2"]
    assert compress_hostlist(["gpu03", "gpu01", "gpu02", "gpu07", "login1"]) == "gpu[01-03,07],login1"
    assert expand_hostlist("") == [] and expand_hostlist(None) == []
    assert compress_hostlist(["n9", "n10", "n11"]) in ("n[10-11],n9", "n9,n[10-11]")


def test_tres_and_gres():
    t = parse_tres("cpu=4,mem=8G,node=1,gres/gpu=2")
    assert t["cpu"] == 4 and t["mem"] == 8192 and t["gres/gpu"] == 2
    assert parse_tres("mem=375G")["mem"] == 384000
    assert parse_gres_gpus("gpu:a100:4(S:0-1),gpu:2") == 6
    assert parse_gres_gpus("gres/gpu:2") == 2
    assert parse_gres_gpus("gpu:4(IDX:0-3)") == 4
    assert parse_gres_gpus("") == 0 and parse_gres_gpus("bandwidth:10") == 0


def test_durations_and_times():
    assert parse_duration("90") == 5400
    assert parse_duration("2h") == 7200
    assert parse_duration("1-12:00:00") == 129600
    assert parse_duration("01:30:00") == 5400
    assert parse_when("+2h", now=1000) == 8200
    assert parse_when("-30m", now=10000) == 8200
    assert parse_when("1700000000") == 1700000000
    assert fmt_dur(3725) == "1h02m" and fmt_dur(90000) == "1d01h00m"
