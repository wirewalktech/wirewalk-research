#!/bin/bash
# Load the probes on this machine and prove they count. Run as root on a
# cgroup v2 host; a Slurm node is best, but any such Linux box will do.
#
#   ./selftest.sh [directory with *.bpf.o] [directory on the filesystem to test]
#
# It writes and reads a 100 MB file from inside a stand-in job cgroup, checks
# the per-job counters and the checkpoint record, then unloads everything.
# It also checks network accounting and the stray-program log when those load.
# It does not load the scheduler and never turns on stray enforcement.
set -u
OBJ=$(cd "${1:-$(dirname "$0")}" && pwd)
DIR=${2:-/tmp}
ROOT=$(cd "$(dirname "$0")/.." && pwd)
export PYTHONPATH=$ROOT${PYTHONPATH:+:$PYTHONPATH}
W="python3 -m wwslurm"
JOB=999999999
fail=0
ok()  { echo "PASS  $1"; }
bad() { echo "FAIL  $1"; fail=1; }

[ "$(id -u)" = 0 ] || { echo "run as root"; exit 2; }
echo "kernel $(uname -r), $(bpftool version 2>/dev/null | head -1)"
$W knode check

made_scope=""
if ! ls -d /sys/fs/cgroup/system.slice/*slurmstepd.scope >/dev/null 2>&1; then
  made_scope=/sys/fs/cgroup/system.slice/wwselftest_slurmstepd.scope
  mkdir -p "$made_scope" || { echo "cannot create a test cgroup"; exit 2; }
fi
scope=$(python3 -c 'from wwslurm import kernel; print(kernel.find_scope()[0])') || exit 2
cg=$scope/job_$JOB
mkdir "$cg" || { echo "cannot create $cg"; exit 2; }
cleanup() {
  $W knode unload >/dev/null 2>&1
  rm -f "$DIR/wwselftest.ckpt"
  rmdir "$cg" 2>/dev/null
  [ -n "$made_scope" ] && rmdir "$made_scope" 2>/dev/null
}
trap cleanup EXIT

if $W knode load --objects "$OBJ" --all-fs --ckpt-min-mb 64 --with oom,net,strays; then ok "probes loaded and attached"; else bad "probes failed to load"; exit 1; fi

# Do the I/O from inside the stand-in job cgroup.
( echo $BASHPID > "$cg/cgroup.procs"
  dd if=/dev/zero of="$DIR/wwselftest.ckpt" bs=1M count=100 conv=fsync status=none
  cat "$DIR/wwselftest.ckpt" > /dev/null )
# And the same amount from outside any job, which must not be counted.
dd if=/dev/zero of="$DIR/wwselftest.ckpt" bs=1M count=100 status=none

python3 - "$JOB" <<'PY' && ok "per-job I/O and checkpoint detection" || bad "per-job I/O and checkpoint detection"
import sys, time
from wwslurm import kernel as k
job = sys.argv[1]
scope = k.find_scope()[0]
jobs = k.jobs_by_cgid(scope)
io = k.read_io(k.dump(k.map_path("wwjob", "ww_io")), jobs)
tot = dict.fromkeys(k.IO_FIELDS, 0)
for (j, fs), v in io.items():
    if j == job:
        print(f"  job {j} on {fs}: {v}")
        for f in tot: tot[f] += v[f]
MB = 1 << 20
errs = []
if not 100 * MB <= tot["wbytes"] < 110 * MB: errs.append(f"wrote 100 MB in the job, counted {tot['wbytes'] / MB:.1f} MB")
if not 100 * MB <= tot["rbytes"] < 110 * MB: errs.append(f"read 100 MB in the job, counted {tot['rbytes'] / MB:.1f} MB")
if tot["opens"] < 2: errs.append(f"expected at least 2 opens, saw {tot['opens']}")
if tot["fsyncs"] < 1: errs.append(f"expected an fsync, saw {tot['fsyncs']}")
ck = k.read_ckpts(k.dump(k.map_path("wwjob", "ww_ckpt")), jobs).get(job)
print(f"  checkpoint record: {ck}")
if not ck: errs.append("no checkpoint recorded for the job")
else:
    if ck["name"] != "wwselftest.ckpt": errs.append(f"checkpoint name {ck['name']!r}")
    if abs(ck["ts"] - time.time()) > 120: errs.append("checkpoint time is off by more than two minutes")
    if not k.new_ckpts({job: ck}, {}): errs.append("checkpoint did not pass the file-name filter")
for e in errs: print("  " + e)
sys.exit(1 if errs else 0)
PY

if [ -e /sys/fs/bpf/ww_fault_seq ]; then
  ip link add wwselftest0 type dummy 2>/dev/null && ip link set wwselftest0 up && ip link set wwselftest0 down
  ip link del wwselftest0 2>/dev/null
  python3 - <<'PY' && ok "fault log readable (link-down source)" || bad "fault log"
import sys
from wwslurm import kernel as k
ev, seq, lost = k.read_faults(k.dump("/sys/fs/bpf/ww_fault_seq"), k.dump("/sys/fs/bpf/ww_fault_log"), 0, "selftest")
print(f"  {seq} event(s) in the log; {[ (e['kind'], e['detail']) for e in ev][-3:]}")
sys.exit(0)
PY
else
  echo "SKIP  no fault source loaded on this kernel"
fi

# Network accounting: three pings to loopback from inside the stand-in job.
if [ -d /sys/fs/bpf/wwslurm/wwnet ]; then
  ( echo $BASHPID > "$cg/cgroup.procs"; ping -c 3 -q 127.0.0.1 >/dev/null 2>&1 )
  python3 - "$JOB" <<'PY' && ok "per-job network accounting" || bad "per-job network accounting"
import sys
from wwslurm import kernel as k
net = k.read_net(k.dump(k.map_path("wwnet", "ww_net")), k.jobs_by_cgid(k.find_scope()[0])).get(sys.argv[1])
print(f"  {net}")
sys.exit(0 if net and net["tx_pkts"] >= 3 else 1)
PY
else
  echo "SKIP  wwnet did not load"
fi

# Strays, record-only: run a program as an ordinary user outside any job.
if [ -d /sys/fs/bpf/wwslurm/wwstray ]; then
  setpriv --reuid=65534 --regid=65534 --clear-groups /bin/true 2>/dev/null
  python3 - <<'PY' && ok "stray program recorded (and not blocked)" || bad "stray program not recorded"
import sys
from wwslurm import kernel as k
ev, seq, _ = k.read_strays(k.dump(k.map_path("wwstray", "ww_stray_seq")), k.dump(k.map_path("wwstray", "ww_stray_log")), 0, "selftest")
hit = [e for e in ev if e["uid"] == 65534 and e["file"].endswith("/true")]
print(f"  {hit[-1:]}")
sys.exit(0 if hit and not hit[-1]["denied"] else 1)
PY
else
  echo "SKIP  wwstray did not load (needs the bpf LSM)"
fi

[ -d /sys/fs/bpf/wwslurm/wwoom ] && echo "INFO  wwoom loaded; it is exercised only by a real out-of-memory kill" \
  || echo "SKIP  wwoom did not load (needs kernel 6.8 or later)"

[ $fail -eq 0 ] && echo "SELFTEST PASSED" || echo "SELFTEST FAILED"
exit $fail
