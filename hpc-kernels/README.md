# Wirewalk HPC kernels

Linux kernel modules for HPC and AI compute nodes. Each one answers a question
the stock kernel cannot, and each is small enough to read in one sitting.

| Module | Question it answers | How you use it |
|---|---|---|
| **`wwpcache`** | Which filesystem, directory or file is holding the page cache, and can I drop just that? | `wwpcache`, `wwpcache top /scratch`, `wwpcache drop /scratch/job_88213` |
| **`wwhung`** | Which tasks are stuck in uninterruptible sleep right now, for how long, in which Slurm job, inside which driver? | `wwhung`, `wwhung --jobs`, `wwhung --check` |

These are real kernel modules, not eBPF programs. The per-job I/O, network,
fault and OOM probes live next door in
[`slurm-tools/kernel`](../slurm-tools/kernel/README.md) as eBPF, which is the
better tool when it can do the job. The two here need things eBPF cannot do:
walking a superblock's inode list and invalidating pages, and walking every
thread and its kernel stack on a timer.

```mermaid
flowchart LR
  subgraph node[Compute node]
    A[Job tasks] -->|read, write| PC[(Page cache)]
    A -->|wait on| FS[Filesystem and GPU drivers]
    PC -.-> W1[wwpcache<br/>per mount, tree, file]
    FS -.-> W2[wwhung<br/>blocked tasks by job]
  end
  W1 --> E[Epilog: drop the job's scratch cache]
  W1 --> B[Benchmarks: cold cache for one path]
  W2 --> H[HealthCheckProgram: drain the node]
  W2 --> L[Kernel log: job and driver named]
```

## What it has been run on

Read this before loading anything on a node people depend on.

| Kernel | Build | Loaded and tested |
|---|---|---|
| 5.14.0-741.38.1.el9_9 (Rocky 9) | clean | All checks pass in a QEMU VM. `wwhung` cannot name the blocking function on this kernel; see below. |
| 6.8.0-163 (Ubuntu 24.04) | clean, also with `W=1` and through DKMS | All checks pass in a QEMU VM |
| 7.0.0-56 (Ubuntu 24.04 HWE) | clean, also with `W=1` | All checks pass in a QEMU VM |
| 6.8.12 built with KASAN, lockdep (`PROVE_LOCKING`, `PROVE_RCU`), `DEBUG_ATOMIC_SLEEP` and kmemleak | clean | All checks pass in a QEMU VM with no report from any of the checkers |

The test boots each kernel, loads the modules, and runs about forty checks:
exact page counts per tree and per file, a drop that frees one tree and
leaves its neighbour untouched, hundreds of walks while files are being
created and deleted underneath, unmount afterwards (which fails if an inode
reference leaked), a task put into uninterruptible sleep inside a Slurm-style
job cgroup and found with the right job id, state and function, unload, and a
kernel log free of warnings. `make test-vm` reruns it; it needs no root.

The fourth row is the one that matters most for code like this. Distribution
kernels ship with the lock and memory checkers off, so a use-after-free or a
sleep under a spinlock can pass every functional test. The debug kernel runs
the same checks with those checkers on, including the walks during file
churn.

What has **not** been done:

- No run on real hardware, and none on a node with a job running.
- `wwpcache` has only been exercised on ext4. Lustre, NFS, BeeGFS and XFS use
  the page cache the same way and should behave the same, but nobody has
  checked.
- `wwhung` has only seen a test module's sleep and a `vfork` wait, never a
  real hung GPFS, Lustre, NFS or NVIDIA driver call.
- x86-64 only so far. Nothing is x86-specific by design, but arm64 has not
  been built.
- RHEL 8 (4.18) is not supported and has not been tried.

## Build and install

```sh
make                            # against the running kernel
make KVER=5.14.0-503.el9.x86_64 # against another installed kernel
sudo make install               # modules, then bin/wwpcache and bin/wwhung into /usr/local/sbin
sudo modprobe wwpcache
sudo modprobe wwhung
```

Needs the kernel's build tree (`kernel-devel` or `linux-headers`) and gcc.
For rebuilds on kernel updates, `dkms.conf` is included:

```sh
sudo cp -r hpc-kernels /usr/src/wirewalk-hpc-kernels-0.1.0
sudo dkms install wirewalk-hpc-kernels/0.1.0
```

On nodes with Secure Boot the modules must be signed with a key the node
trusts (a MOK), like any out-of-tree module. Loading an unsigned module on a
node without Secure Boot marks the kernel as tainted; that is expected.

## wwpcache: page cache per mount, tree or file

`/proc/meminfo` gives one cached-memory number for the node and
`vm.drop_caches` drops all of it. On a compute node that is too coarse: you
cannot see whether the 180 GB of cache is last night's dataset on local NVMe
or something a running job needs, and clearing it for a benchmark wipes every
other job's warm data too.

```console
# wwpcache
FSTYPE     DEV             CACHED_MB      FILES  MOUNTPOINT
xfs        nvme0n1p1        181204.3      48211  /scratch
nfs4       0:52               2210.0        913  /home
ext4       sda2                412.7       2290  /

# wwpcache top -n 3 /scratch
181204.3 MB cached in 48211 files (mount scope, xfs on nvme0n1p1); paths are relative to the filesystem root
   96000.0 MB  /job_88213/shards/train-000.tar
   41200.5 MB  /job_88213/shards/train-001.tar
    8100.0 MB  /job_88101/ckpt/step-90000.pt

# wwpcache drop /scratch/job_88213
dropped 137200.5 MB from 31002 files; 0.0 MB left (dirty, mapped or in use) [tree scope, 412 ms]
```

(The numbers above are an illustration of the format, not a measurement.)

The path decides the scope: a mount point means the whole filesystem, any
other directory means that tree, a regular file means that file.

Two places it earns its keep:

- **Epilog.** `wwpcache drop "$SCRATCH/job_$SLURM_JOB_ID"` gives the memory
  back before the next job starts, without touching other jobs' cache.
- **Benchmarks.** `wwpcache drop /lustre/bench/ior` gives a cold-cache run for
  one directory on a node that is otherwise busy.

What to know:

- Only clean pages that no process has mapped are dropped, the same rule as
  `vm.drop_caches`. Run `sync` first if the files were just written. Nothing
  is ever lost by a drop.
- It counts file data in the Linux page cache. GPFS keeps file data in its
  own pagepool, so GPFS mounts will show close to nothing here; that is
  correct, not a bug. Filesystem metadata is not counted either.
- A cached file can outlive its last name in memory. In tree scope there is
  then no way to tell which directory it belongs to, so it is reported as
  `noname` and left alone. A mount-scope drop still frees it.
- Cost follows the number of inodes the filesystem has in memory, not the
  size of the tree on disk. The inode list lock is released every 1024
  inodes, so a walk over millions of inodes does not stall the filesystem.
- tmpfs shows up in the report (it is page cache) but cannot be dropped;
  delete the files instead.
- Root only. Every drop is logged to the kernel log with who asked.

The raw interface, for scripts that do not want the wrapper: open
`/proc/wwpcache` read-write, write `stat PATH`, `top N PATH` or `drop PATH`,
read the answer from the same descriptor.

```sh
exec 3<>/proc/wwpcache; echo "stat /scratch" >&3; cat <&3; exec 3>&-
# scope=mount fstype=xfs dev=nvme0n1p1 sb_inodes=51020 cached_inodes=48211 cached_kb=185553203 noname_inodes=0 noname_kb=0 ms=6
```

## wwhung: blocked tasks by job and driver

When a filesystem server or a GPU driver stops answering, the tasks waiting
on it sit in state D and the job looks alive. The kernel's hung-task detector
speaks up after two minutes, only in the kernel log, ignores killable waits
(which is how NFS waits), and does not know what a job is.

```console
# wwhung
TID      TGID     UID    STATE   SECS JOB        WHERE                                    COMM             CGROUP
41822    41822    5012   D         94 88213      mmfs26:cxiWaitEventWait                  python           /system.slice/slurmstepd.scope/job_88213/step_0/user/task_0
41907    41822    5012   D         94 88213      mmfs26:cxiWaitEventWait                  pt_data_worker   /system.slice/slurmstepd.scope/job_88213/step_0/user/task_0
39011    39011    5044   K         31 88190      nfs:nfs_wait_bit_killable                tar              /system.slice/slurmstepd.scope/job_88190/step_batch/user/task_0
# shown=3 tracked=3 untracked=0 interval_ms=5000 min_secs=10 where=1

# wwhung --jobs
JOB         TASKS MAX_SECS  WHERE
88213           2       94  mmfs26:cxiWaitEventWait
88190           1       31  nfs:nfs_wait_bit_killable
```

(Again an illustration of the format; the function names are examples.)

`wwhung --check` prints nothing and exits 0 on a healthy node, and prints one
line and exits 2 otherwise, which is the contract Slurm's
`HealthCheckProgram` wants:

```sh
# in the node health script
wwhung --check --min 120 || scontrol update nodename="$(hostname -s)" state=drain reason="tasks blocked in kernel"
```

How it works: every `interval_ms` (default 5000) it looks at every thread. A
thread in uninterruptible sleep whose context-switch count has not moved
since the last look is still in the same sleep. `WHERE` is the innermost
stack frame that belongs to a loadable module, so the driver at fault is
named even when the task is several layers deep in generic wait code.

Module parameters, all changeable at run time under
`/sys/module/wwhung/parameters/`:

| Parameter | Default | Meaning |
|---|---|---|
| `interval_ms` | 5000 | Time between looks |
| `min_secs` | 10 | List tasks blocked at least this long |
| `warn_secs` | 60 | Log a task once in the kernel log at this age; 0 turns it off |
| `log_stack` | off | Add the task's full stack to that log entry |
| `kthreads` | off | Track kernel threads too |
| `max_tasks` | 8192 | Table size; tasks beyond it are counted as `untracked` |

What to know:

- **`WHERE` needs a newer kernel.** Naming the function safely takes
  `stack_trace_save_tsk()`, which some older kernels do not export to
  modules. RHEL 9's 5.14 is one of them (tested); 6.8 and 7.0 have it. Built
  without it the column reads `?` and everything else works. Set
  `log_stack=1` and the stack goes to the kernel log at `warn_secs` instead.
  The build checks the kernel's own symbol list, so a vendor kernel that has
  the export gets the column.
- `JOB` comes from the cgroup v2 path (`.../job_<id>/...`), so it needs
  Slurm's `cgroup/v2` plugin. On cgroup v1 the column is `-`.
- `SECS` counts from the first look that found the task asleep, so it can
  read low by up to one interval.
- State K (killable) includes some waits that are normal, such as a parent
  waiting for a `vfork` child. Use `--min` to look only at long ones.
- At most five individual log lines are written per look; beyond that one
  summary line says how many more. A dead filesystem with thousands of
  waiters will not flood the log.
- The walk gives way to other work every 1024 threads.

## Tests

```sh
make test-vm                                   # every installed kernel that has a build tree and a vmlinuz
VMLINUZ_DIR=/path/to/boot tests/vm-test.sh 6.8.0-163-generic
```

`tests/vm-test.sh` builds the modules for each kernel, packs them with a
static busybox into an initramfs, boots QEMU (KVM if available, otherwise
emulation, about a minute per kernel) and runs `tests/guest-init.sh` as init.
`tests/wwtest_block` is a helper module that puts its caller into
uninterruptible sleep on request; it exists for the test and should not be
installed on a cluster.

## Roadmap

Candidates for this directory, roughly in the order they look worth doing.
Anything that eBPF can do goes to `slurm-tools/kernel` instead.

| Idea | Why a module | State |
|---|---|---|
| Drop a finished job's page cache automatically when its cgroup goes away | Needs the invalidation path `wwpcache` already has, triggered from the kernel | Not started |
| Training-data cache on local NVMe with a job-scoped lifetime | A block-layer target; dm-cache and bcache do not know about jobs | Not started; large |
| NUMA, GPU and NIC locality report with PCIe link width and speed checks | Mostly readable from sysfs already; may end up a script | Not started |
| `wwhung` on older kernels: name the blocking function without the missing export | Needs a safe way to pin another task's stack | Open question |

## Licence

GPL-2.0, as the kernel requires of modules that use its GPL-only symbols.
