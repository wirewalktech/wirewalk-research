#!/bin/busybox sh
# Runs as /init inside the test VM. Loads each module, exercises it, unloads
# it, and checks the kernel log. Prints "WWTEST PASS" or "WWTEST FAIL".
/bin/busybox mkdir -p /sbin /usr/bin /usr/sbin /proc /sys /dev /scratch /tmp
/bin/busybox --install -s
export PATH=/ww/bin:/bin:/sbin:/usr/bin:/usr/sbin
mount -t proc proc /proc
mount -t sysfs sys /sys
mount -t devtmpfs dev /dev
mount -t cgroup2 none /sys/fs/cgroup

FAILED=0
ok()   { echo "  ok    $*"; }
fail() { echo "  FAIL  $*"; FAILED=1; }
# check DESCRIPTION COMMAND...
check() { d=$1; shift; if "$@" >/dev/null 2>&1; then ok "$d"; else fail "$d"; fi; }
kv()   { tr ' ' '\n' | sed -n "s/^$1=//p"; }
q()    { exec 3<>/proc/wwpcache; echo "$1" >&3; cat <&3; exec 3>&-; }

echo "=== kernel $(uname -r)"
# Disk and ext4 drivers, on kernels that ship them as modules. A CPU-specific
# helper may refuse to load in the VM; the mount below is the real check.
for ko in /ww/kmod/*.ko; do [ -e "$ko" ] && insmod "$ko" 2>/dev/null; done

echo "=== wwpcache"
check "module loads" insmod /ww/mod/wwpcache.ko
mount -t ext4 /dev/vda /scratch || fail "mount scratch"
mkdir -p /scratch/jobA/many /scratch/jobB
dd if=/dev/zero of=/scratch/jobA/f1 bs=1M count=8 2>/dev/null
dd if=/dev/zero of=/scratch/jobA/f2 bs=1M count=4 2>/dev/null
dd if=/dev/zero of=/scratch/jobB/g1 bs=1M count=16 2>/dev/null
i=0; while [ $i -lt 3000 ]; do echo x > /scratch/jobA/many/f$i; i=$((i + 1)); done
sync

A=$(q "stat /scratch"); echo "  $A"
[ "$(echo "$A" | kv scope)" = mount ] && ok "mount scope" || fail "mount scope"
[ "$(echo "$A" | kv fstype)" = ext4 ] && ok "fstype reported" || fail "fstype"
[ "$(echo "$A" | kv cached_kb)" -ge 40000 ] && ok "mount total >= 40 MB" || fail "mount total"

A=$(q "stat /scratch/jobA"); echo "  $A"
[ "$(echo "$A" | kv scope)" = tree ] && ok "tree scope" || fail "tree scope"
# 8 MB + 4 MB + 3000 one-page files
[ "$(echo "$A" | kv cached_kb)" -eq $((12288 + 12000)) ] && ok "tree total exact (24288 kB)" || fail "tree total"
[ "$(echo "$A" | kv cached_inodes)" -eq 3002 ] && ok "tree file count exact (3002)" || fail "tree file count"

A=$(q "stat /scratch/jobB/g1")
[ "$(echo "$A" | kv scope)" = file ] && [ "$(echo "$A" | kv cached_kb)" -eq 16384 ] && ok "file scope exact (16384 kB)" || fail "file scope: $A"

A=$(q "top 2 /scratch"); echo "$A" | sed 's/^/  /'
[ "$(echo "$A" | sed -n 2p)" = "16384	/jobB/g1" ] && ok "top: largest file first" || fail "top first line"
[ "$(echo "$A" | sed -n 3p)" = "8192	/jobA/f1" ] && ok "top: second file" || fail "top second line"

check "rejects unknown command" sh -c '! echo bogus /scratch > /proc/wwpcache'
check "rejects relative path" sh -c '! echo "stat scratch" > /proc/wwpcache'
check "rejects missing path" sh -c '! echo "stat /nonexistent" > /proc/wwpcache'
check "rejects top 0" sh -c '! echo "top 0 /scratch" > /proc/wwpcache'

# Walk while files are created and deleted underneath it.
( i=0; while [ $i -lt 1500 ]; do echo y > /scratch/jobB/t$i; rm -f /scratch/jobA/many/f$i; i=$((i + 1)); done ) &
churn=$!
n=0; while kill -0 $churn 2>/dev/null; do q "stat /scratch/jobA" >/dev/null; q "top 5 /scratch" >/dev/null; n=$((n + 1)); done
wait $churn; ok "walked $n times during create/delete churn"
sync

A=$(q "drop /scratch/jobA"); echo "  $A"
[ "$(echo "$A" | kv dropped_kb)" -eq $((12288 + 6000)) ] && ok "tree drop freed exactly what was cached (18288 kB)" || fail "tree drop amount"
[ "$(q "stat /scratch/jobA" | kv cached_kb)" -eq 0 ] && ok "tree empty after drop" || fail "tree not empty after drop"
[ "$(q "stat /scratch/jobB/g1" | kv cached_kb)" -eq 16384 ] && ok "other tree untouched by drop" || fail "other tree lost cache"

wwpcache > /tmp/rep; sed 's/^/  /' /tmp/rep
grep -q '^ext4 .*/scratch$' /tmp/rep && ok "wwpcache report lists the filesystem" || fail "report"
wwpcache top -n 3 /scratch | sed 's/^/  /'
wwpcache drop /scratch | sed 's/^/  /'
[ "$(q "stat /scratch" | kv cached_kb)" -eq 0 ] && ok "mount empty after mount-scope drop" || fail "mount not empty: $(q "stat /scratch")"

# Dirty pages must survive a drop.
dd if=/dev/zero of=/scratch/dirty bs=1M count=4 2>/dev/null
A=$(q "drop /scratch/dirty")
[ "$(echo "$A" | kv left_kb)" -gt 0 ] && ok "dirty pages are not dropped" || echo "  note  dirty file was already written back ($A)"
sync

check "unmount succeeds (no inode references leaked)" umount /scratch
check "module unloads" rmmod wwpcache

echo "=== wwhung"
check "module loads" insmod /ww/mod/wwhung.ko interval_ms=1000 min_secs=3 warn_secs=6 log_stack=1
check "test helper loads" insmod /ww/mod/wwtest_block.ko
CG=/sys/fs/cgroup/system.slice/slurmstepd.scope/job_4242/step_0/user/task_0
mkdir -p $CG
[ "$(wwhung --check; echo $?)" = 0 ] && ok "--check is quiet and exits 0 when nothing is blocked" || fail "--check on idle system"
CG=$CG sh -c 'echo $$ > $CG/cgroup.procs; echo 20 > /proc/wwtest_block' &
/ww/bin/vforkwait 20 &
sleep 9
cat /proc/wwhung | sed 's/^/  /'
L=$(grep job_4242 /proc/wwhung)
[ -n "$L" ] && ok "blocked task listed" || fail "blocked task not listed"
[ "$(echo "$L" | cut -f4)" = D ] && ok "state D" || fail "state"
[ "$(echo "$L" | cut -f5)" -ge 3 ] && ok "blocked seconds counted" || fail "seconds"
[ "$(echo "$L" | cut -f6)" = 4242 ] && ok "Slurm job id from cgroup path" || fail "job id"
WHERE=$(grep -c 'where=1' /proc/wwhung)
if [ "$WHERE" = 1 ]; then
	[ "$(echo "$L" | cut -f7)" = "wwtest_block:wwtest_block_here" ] && ok "blocking module and function named" || fail "where: $(echo "$L" | cut -f7)"
else
	[ "$(echo "$L" | cut -f7)" = "?" ] && ok "WHERE is ? (this kernel does not export the stack walker)" || fail "where: $(echo "$L" | cut -f7)"
fi
L=$(grep vforkwait /proc/wwhung)
[ "$(echo "$L" | cut -f4)" = K ] && ok "killable wait listed as K" || fail "killable wait: $L"
if [ "$WHERE" = 1 ]; then
	echo "$L" | cut -f7 | grep -q '^kernel:' && ok "kernel frame named when no module is involved" || fail "kernel where"
fi
wwhung --jobs | sed 's/^/  /'
wwhung --check | sed 's/^/  /'
wwhung --check >/dev/null; [ $? = 2 ] && ok "--check exits 2 when tasks are blocked" || fail "--check exit code"
dmesg | grep -q 'wwhung: pid .* job 4242 blocked' && ok "kernel log line after warn_secs" || fail "no kernel log line"
dmesg | grep -q 'wwtest_block_here+' && ok "log_stack=1 put the full stack in the kernel log" || fail "no stack in kernel log"
wait
sleep 3
grep -q 'shown=0' /proc/wwhung && ok "table empties when the tasks wake" || fail "stale entries: $(cat /proc/wwhung)"
check "module unloads" rmmod wwhung
check "test helper unloads" rmmod wwtest_block

# On a debug kernel with kmemleak, ask it whether anything was leaked.
mount -t debugfs none /sys/kernel/debug 2>/dev/null
KML=/sys/kernel/debug/kmemleak
if [ -e $KML ]; then
	echo "=== kmemleak"
	echo scan > $KML; sleep 6; echo scan > $KML
	if [ -s $KML ]; then cat $KML; fail "kmemleak reports unreferenced objects"; else ok "kmemleak: nothing leaked"; fi
fi

echo "=== kernel log"
dmesg | grep -E 'wwpcache:|wwhung:' | sed 's/^/  /'
# "Call Trace" is expected twice: the two stacks log_stack=1 asked for.
# Lockdep, KASAN, atomic-sleep and refcount reports all start with BUG: or WARNING:.
if dmesg | grep -E 'BUG:|WARNING:|Oops|rcu.*stall|unreferenced object' ||
   [ "$(dmesg | grep -c 'Call Trace')" -ne 2 ]; then
	fail "kernel complained"
else
	ok "no warnings, oopses or leaks in the kernel log"
fi

[ $FAILED = 0 ] && echo "WWTEST PASS $(uname -r)" || echo "WWTEST FAIL $(uname -r)"
poweroff -f
