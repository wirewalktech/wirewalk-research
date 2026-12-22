#!/bin/bash
# End-to-end checks against a real Slurm controller started by cluster.sh.
#   SLURM_PREFIX=/opt/slurm ./run.sh
# Takes about five minutes. Exits non-zero if any check fails.
set -u
HERE=$(cd "$(dirname "$0")" && pwd)
ROOT=$(cd "$HERE/../.." && pwd)
P=${SLURM_PREFIX:?set SLURM_PREFIX}
export SBATCH_OUTPUT=/dev/null
export PATH=$P/bin:$P/sbin:$PATH PYTHONPATH=$ROOT WWSLURM_DB=$(mktemp -u /tmp/wwit-XXXX.db)
W="python3 -m wwslurm"
fail=0
ok()  { echo "PASS  $1"; }
bad() { echo "FAIL  $1"; fail=1; }
check() { if eval "$2"; then ok "$1"; else bad "$1"; fi; }

echo "Slurm $(scontrol --version | awk '{print $2}'), $(python3 --version)"

echo "--- 1. recorder, replay, planner, explain, what-if"
cp "$ROOT/plugins/job_submit/job_submit.lua" $P/etc/
EXTRA_CONF="JobSubmitPlugins=lua" "$HERE/cluster.sh" up || exit 1
$W record --once; t_idle=$(date +%s); sleep 2
scontrol update nodename=gpu04 state=drain reason="integration test"
a=$(sbatch --parsable -p gpu -N2 --gres=gpu:4 -t 30 --wrap "sleep 900")
b=$(sbatch --parsable -p gpu -N1 --gres=gpu:2 -t 10 --comment "io=heavy" --wrap "sleep 900")
c=$(sbatch --parsable -p gpu -N3 --gres=gpu:4 -t 60 --wrap "sleep 900")
d=$(sbatch --parsable -p gpu -N1 --gres=gpu:4 -t 20 --wrap "sleep 900")
sleep 12; $W record --once
check "job_submit.lua tagged power and I/O licenses" \
  '[ "$(squeue -h -j $b -o %W)" = "power_kw:2,io_gpfs0:10" ] && [ "$(squeue -h -j $a -o %W)" = "power_kw:5" ]'
for j in $c $d; do
  mine=$($W plan | awk -v j=$j '$1==j{print $5" "$6}'); theirs=$(squeue -h -j $j -o %S | tr T ' ')
  diff=$(( $(date -d "$mine" +%s) - $(date -d "$theirs" +%s) )); diff=${diff#-}
  check "planned start of job $j within 90s of Slurm's backfill estimate (planner $mine, Slurm $theirs)" '[ $diff -le 90 ]'
done
check "explain names the running job that blocks job $c" "$W explain $c | grep -q 'It starts when job $a'"
check "explain attributes job $d's wait to higher-priority job $c" "$W explain $d | grep -q 'job $c (root, priority'"
check "replay shows gpu04 idle before the drain and draining after" \
  '$W replay --at=$t_idle | grep -q "IDLE  *8 " && $W replay | grep -q "IDLE+DRAIN  *1  gpu04"'
check "history records the drain reason" '$W history node gpu04 | grep -q "integration test"'
check "what-if: resuming gpu04 starts job $d at once" \
  "$W whatif --resume gpu04 | grep -E \"^ *$d \" | grep -q -- '-1h'"
check "what-if --fail-over exits 2 when a drain delays work past the limit" \
  "$W whatif --drain 'gpu[01-03]' --until +6h --fail-over 30m >/dev/null; [ \$? -eq 2 ]"
scontrol update nodename=gpu04 state=resume

echo "--- 2. budget governor"
echo 300 > /tmp/wwit-load
cat > /tmp/wwit-gov.json <<JSON
{"budgets":[{"name":"gpfs0-io","license":"io_gpfs0","total":100,"calm":2,
 "probe":{"type":"file","file":"/tmp/wwit-load"},
 "levels":[{"above":0,"allow":100},{"above":50,"allow":60},{"above":200,"allow":20}]}]}
JSON
rm -f /tmp/wwit-gs.json; $W gov /tmp/wwit-gov.json --apply --state /tmp/wwit-gs.json
e=$(sbatch --parsable -N1 -t 5 --comment "io=15" --wrap "sleep 60"); f=$(sbatch --parsable -N1 -t 5 --wrap "sleep 60")
sleep 8
check "under storage pressure (20 tokens allowed, 10 in use) a 15-token job waits for licenses" '[ "$(squeue -h -j $e -o "%T %r")" = "PENDING Licenses" ]'
check "a job without I/O tokens is not held back" '[ "$(squeue -h -j $f -o %T)" = "RUNNING" ]'
echo 5 > /tmp/wwit-load
$W gov /tmp/wwit-gov.json --apply --state /tmp/wwit-gs.json >/dev/null
check "one calm sample does not reopen the gate" 'scontrol show res wwgov_io_gpfs0 | grep -q "Licenses=io_gpfs0:80"'
$W gov /tmp/wwit-gov.json --apply --state /tmp/wwit-gs.json >/dev/null; sleep 8
check "after two calm samples the reservation is gone and the job runs" \
  '! scontrol show res wwgov_io_gpfs0 2>/dev/null | grep -q Licenses= && [ "$(squeue -h -j $e -o %T)" = "RUNNING" ]'

echo "--- 3. trust score"
printf '{"ts": %s, "node": "gpu02", "kind": "xid_fatal"}\n{"ts": %s, "node": "gpu02", "kind": "xid_fatal"}\n{"ts": %s, "node": "gpu02", "kind": "link_flap"}\n' $(date +%s) $(date +%s) $(date +%s) > /tmp/wwit-faults.jsonl
$W trust --events /tmp/wwit-faults.jsonl --apply >/dev/null
check "suspect node gets a high weight and the ww_suspect feature" '[ "$(sinfo -h -n gpu02 -o "%w %f")" = "5001 a100,ww_suspect" ]'
check "drained-then-resumed gpu04 is on probation from recorded history" 'sinfo -h -n gpu04 -o %f | grep -q "ww_"'
scancel -u $(id -un); sleep 3
g=$(sbatch --parsable -p gpu -N1 --gres=gpu:4 -t 5 -C ww_trusted --wrap "sleep 30"); sleep 8
check "a job asking for ww_trusted avoids the suspect node" '[ "$(squeue -h -j $g -o %N)" != "gpu02" ] && [ "$(squeue -h -j $g -o %T)" = "RUNNING" ]'

echo "--- 4. lost-work preemption"
if [ -n "${SKIP_PREEMPT:-}" ]; then
  echo "SKIP  preemption checks (SKIP_PREEMPT set)"
elif [ -f $P/lib/slurm/preempt_lostwork.so ]; then
  export EXTRA_PARTS="PartitionName=urgent Nodes=gpu[01-04] MaxTime=1:00:00 State=UP PriorityTier=10"
  victims() {
    EXTRA_CONF="PreemptType=$1
PreemptMode=REQUEUE" "$HERE/cluster.sh" up || exit 1
    ids=(); for n in 1 2 3 4; do ids+=($(sbatch --parsable -p gpu -N1 --gres=gpu:4 -t 60 --wrap "sleep 900")); done
    sleep 75
    shift; for i in "$@"; do SLURM_JOB_ID=${ids[$((i-1))]} $W ckpt; done
    sbatch -p urgent -N2 --gres=gpu:4 -t 10 --wrap "sleep 30" >/dev/null; sleep 12
    squeue -h -t PD -o %i | sort -n | tr '\n' ' '
  }
  v=$(victims preempt/partition_prio)
  check "control: stock preempt/partition_prio requeues jobs 1 and 2 (got: $v)" '[ "$v" = "1 2 " ]'
  v=$(victims preempt/lostwork 3 4)
  check "preempt/lostwork requeues the two jobs that just checkpointed, 3 and 4 (got: $v)" '[ "$v" = "3 4 " ]'
  v=$(victims preempt/lostwork 2 4)
  check "preempt/lostwork with checkpoints on 2 and 4 requeues 2 and 4 (got: $v)" '[ "$v" = "2 4 " ]'
else
  echo "SKIP  preempt_lostwork.so is not installed in $P/lib/slurm"
fi
"$HERE/cluster.sh" down
[ $fail -eq 0 ] && echo "ALL CHECKS PASSED" || echo "SOME CHECKS FAILED"
exit $fail
