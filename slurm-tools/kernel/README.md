# Kernel probes

eBPF programs that give the scheduler tools facts only the kernel has, plus
per-job power from counters the node already exposes.
They attach to a running kernel through `bpftool`; there is no kernel module
to build against each kernel version and nothing to rebuild on a kernel
update.

| Program | What the kernel sees | Where it goes |
|---|---|---|
| `wwjob` (I/O) | Bytes, calls, opens and fsyncs per Slurm job and filesystem, including GPFS, Lustre and NFS | `wwslurm knode top`; the governor's `jobio` probe |
| `wwjob` (checkpoints) | A job closing a large file it just wrote | `ckpt=<time>` in the job comment, read by `preempt/lostwork` |
| `wwfault_*` | EDAC memory errors, machine checks, NVIDIA Xid lines, links losing carrier | JSON lines for `wwslurm trust --events` |
| `wwsched` | Which runnable tasks belong to a job | A sched_ext CPU scheduler that runs job tasks first |
| `wwnet` | Bytes and packets per job over the kernel network stack | `wwslurm knode net` |
| `wwstray` | User programs started outside any job | A log of strays; optionally refuses them |
| `wwoom` | An OOM victim's memory breakdown at the moment it was chosen | JSON lines with a plain-English verdict |
| (no probe) | RAPL and GPU power, split by each job's CPU time and GPU use | `wwslurm knode energy`; the governor's `jobpower` probe |

## Status: compiled, not yet loaded

**These programs have not run in a kernel.** The workspace they were written
in refuses the `bpf()` system call, has cgroup v1 and has no sched_ext. What
has been checked:

- All nine objects compile clean with `-Wall -Werror` (clang 18, CO-RE),
  `wwsched` against the sched_ext project's headers.
- The user-space side has 27 unit tests: map decoding in the byte format
  `bpftool` prints, struct layouts compared with the C compiler's, cgroup
  lookup, rate maths, checkpoint and fault handling, the governor probe.
- The `ras:mc_event`, `printk:console` and `oom:mark_victim` tracepoint
  layouts the programs rely on were read from a live 6.18 kernel and match.
- Per-job energy needs no eBPF. Its arithmetic is unit-tested against made-up
  RAPL, cgroup and `nvidia-smi` data; it has not read a real RAPL counter.

What has not: the kernel verifier's opinion of each program, attachment,
whether counters match real I/O, the `bpftool` command lines, and everything
about the scheduler's behaviour. `selftest.sh` checks the first four on a real
machine in about ten seconds. Run it on one node before anything else, and
expect to send back a verifier message or two.

## Requirements on the node

- cgroup v2 with Slurm's `CgroupPlugin=cgroup/v2` (job attribution uses cgroup ids)
- Kernel with BTF and fentry/fexit: 5.5 or later; RHEL 8.2+ and 9 qualify
- `bpftool` 7.2 or later (for `prog loadall ... autoattach`)
- For `wwsched`: Linux 6.12+ with `CONFIG_SCHED_CLASS_EXT` and `CONFIG_EXT_GROUP_SCHED`

`wwslurm knode check` reports each of these on the node it runs on.

## Build

On one build host with clang, bpftool and libbpf headers:

```sh
cd slurm-tools/kernel
make vmlinux.h          # types of the running kernel
make                    # wwjob, wwfault_*, wwnet, wwstray, wwoom
make sched SCX_INC=/path/to/scx/scheds/include     # wwsched.bpf.o, optional
install -D -t /usr/local/lib/wwslurm/bpf *.bpf.o
```

The objects are relocatable (CO-RE): build once and copy them to every node.

## First run on a node

```sh
sudo ./selftest.sh . /gpfs/gpfs0/scratch    # loads, writes 100 MB in a stand-in job, checks, unloads
```

Then, to leave it running:

```sh
wwslurm knode load                                  # counts gpfs, lustre, nfs, beegfs, cephfs, weka
wwslurm knode top                                   # busiest jobs on this node right now
wwslurm knode agent --io-dir /gpfs/gpfs0/.wwslurm/io --faults /var/lib/wwslurm/faults.jsonl
wwslurm knode unload
```

`--fs NAME` (repeatable) chooses filesystems; `--all-fs` counts everything.
A systemd unit for the agent is in `docs/wwslurm-knode.service`.

## Per-job filesystem I/O

The cgroup v2 io controller accounts for block devices only. I/O to a network
or parallel filesystem never reaches it, so the kernel's own per-job numbers
are blank exactly where an HPC cluster does its I/O. `wwjob` counts at the VFS
layer instead, keyed by job cgroup and filesystem type.

`wwslurm knode top` lists the busiest jobs on the node: read and write MB/s,
calls per second, and opens plus fsyncs per second, per job and filesystem.

Covered: the `read`/`write` system call family. Not covered: `mmap` I/O,
io_uring, `splice`/`sendfile`. A job that maps its dataset will look idle.

Each node's agent publishes its rates as one small JSON file in a shared
directory. The governor on the controller sums them:

```json
{"name": "gpfs0-io", "license": "io_gpfs0", "total": 100, "calm": 4,
 "probe": {"type": "jobio", "dir": "/gpfs/gpfs0/.wwslurm/io", "filesystem": "gpfs", "min_nodes": 8},
 "levels": [{"above": 0, "allow": 100}, {"above": 4000, "allow": 60}, {"above": 8000, "allow": 20}]}
```

`metric` can be `mb_s` (default), `ops_s` or `meta_s`. If fewer than
`min_nodes` have reported in the last two minutes the probe fails and the
governor holds its position. `wwslurm knode top --dir <that directory>` shows
the cluster-wide table.

## Automatic checkpoint detection

`wwjob` tracks bytes written per open file by each job. When the last
reference to a file is dropped and the job wrote at least `--ckpt-min-mb`
(default 64) into it, that is recorded as the job's latest checkpoint, with
the file name. The agent then writes `ckpt=<time>` into the job's comment,
which is what `preempt/lostwork` reads. Jobs need no changes.

The agent only reports files whose names look like checkpoints (`ckpt`,
`checkpoint`, `restart`, `.pt`, `.safetensors`, `.h5` and similar; set your
own with `--pattern`). Without that filter, a job writing large output shards
would look as if it checkpointed constantly and become the preferred
preemption victim while having saved nothing it can restart from. The filter
is a guess about naming; check it against what your users actually write.

A checkpoint written through `mmap` is not seen.

## Fault events

Each source is its own small program writing into one shared log of the last
256 events, so a kernel that lacks one tracepoint still gets the others:

| Program | Source | Becomes |
|---|---|---|
| `wwfault_mc` | `ras:mc_event` (EDAC) | `ecc_corrected`, `ecc_uncorrected` with the DIMM label |
| `wwfault_mce` | `mce:mce_record` | `mce_corrected`, `mce_uncorrected` |
| `wwfault_console` | kernel log lines starting `NVRM: Xid` | `xid_fatal`, `xid_memory`, `xid_other` |
| `wwfault_link` | `netif_carrier_off` | `link_flap` (virtual interfaces ignored, repeats within 60 s collapsed) |

The agent appends them to a JSON-lines file in the format
`wwslurm trust --events` already reads. Collect those files centrally however
you collect logs today.

`wwfault_mce` reads the status register at a fixed offset in the tracepoint
record. The loader checks that offset on the running kernel and skips the
program if it differs. Link-down also fires when someone runs `ip link set
down`; the trust score will count that unless the interface is ignored.

## Job-first CPU scheduler (experimental)

`wwsched` replaces the node's CPU scheduler through sched_ext. Tasks inside a
Slurm job cgroup always run ahead of everything else. System daemons run when
a CPU has no job task to run, get 2 ms slices, and are preempted the moment a
job task wakes on their CPU. Every sixteenth scheduling decision serves system
work first so the node stays reachable under a fully loaded job. Slurm's CPU
binding is untouched: sched_ext never runs a task outside its allowed CPUs.

```sh
wwslurm knode sched-load
wwslurm knode sched-status      # state, plus job/system enqueue and preemption counts
wwslurm knode sched-unload
```

This is the least proven piece here. It compiles; it has never scheduled a
task. Two things make trying it reasonable: the kernel ejects a sched_ext
scheduler that errors or leaves a task unscheduled for five seconds and
returns to the default scheduler by itself, and unloading is one command. Try
it on one drained node with a benchmark you know (an MPI job sensitive to OS
noise, with a system daemon deliberately kept busy) and compare run-to-run
variation with and without it. It uses one global queue per tier, which will
not scale to very large core counts; treat it as a starting point for
measurement and not something to roll out.

## Per-job network accounting

```sh
wwslurm knode load --with oom,net
wwslurm knode net          # RX and TX Mbit/s and packets per second, per job
```

`wwnet` attaches to the cgroup that holds Slurm's job cgroups and counts every
packet by the job that owns the socket. It always lets the packet through.

It sees the kernel network stack only. RDMA and other kernel-bypass traffic
never passes through it, so on an InfiniBand cluster this is IPoIB and
Ethernet: dataset downloads, object storage, NFS over TCP, a job talking to
the internet. It does not show MPI over verbs.

## Strays: user programs outside any job

```sh
wwslurm knode load --with oom,strays                 # record only
wwslurm knode strays                                 # who ran what, how often
wwslurm knode load --with strays --enforce --allow-uid 1200    # refuse them
```

`pam_slurm_adopt` covers SSH. It does not cover cron, `systemd --user`
services, or anything else that starts a user's program without a login.
`wwstray` checks every exec by an ordinary user: if the task is not inside a
job cgroup, it is recorded, and with `--enforce` the exec fails with
"Operation not permitted".

Run it in record-only mode for at least a week and read the list before you
consider enforcing. You will find things you want to keep: monitoring agents
under service accounts with high uids, a license daemon, an admin's own
tools. Add those uids with `--allow-uid`. System accounts below `--uid-min`
(default 1000) and root are never checked.

Enforcement on a login node would lock every user out, since nobody there is
in a job. It is for compute nodes only. It needs `CONFIG_BPF_LSM` and `bpf` in
the kernel's active LSM list (`cat /sys/kernel/security/lsm`); on many
distributions that means adding `lsm=...,bpf` to the kernel command line and
rebooting.

## OOM forensics

Slurm tells you a job ended `OUT_OF_MEMORY`. `wwoom` records what the victim's
memory was made of when the kernel chose it, and the agent turns that into a
sentence:

```sh
wwslurm knode agent --ooms /var/lib/wwslurm/ooms.jsonl ...
```

| The victim's memory was mostly | What it means |
|---|---|
| Its own allocations | The job needs more memory than it asked for, or it leaks |
| Shared memory | Files in `/dev/shm` or a tmpfs scratch, which count against the job |
| File-backed pages | The job maps files; reading in smaller pieces helps more than a bigger request |
| Its own allocations, and not in a job | The node ran out, not a job's limit |

The thresholds behind those sentences (half of resident memory) are a rule of
thumb. The record keeps the raw numbers. Needs kernel 6.8 or later, where the
tracepoint carries the breakdown; the loader checks and skips it otherwise.

## Per-job energy

```sh
wwslurm knode energy                   # this node, over ten seconds
wwslurm knode agent --power-dir /gpfs/gpfs0/.wwslurm/power ...
wwslurm knode energy --dir /gpfs/gpfs0/.wwslurm/power     # whole cluster
```

No eBPF here. CPU and memory power come from the RAPL counters under
`/sys/class/powercap` and are divided between jobs by the CPU time each job's
cgroup used. GPU power comes from `nvidia-smi` and goes to the job whose
processes are on the card. Power that belongs to system work or to idle
hardware is reported as unattributed and is not spread over jobs.

This gives the power budget a measurement in place of the per-job estimate
attached at submit time:

```json
{"name": "site-power", "license": "power_kw", "total": 800, "calm": 3,
 "probe": {"type": "jobpower", "dir": "/gpfs/gpfs0/.wwslurm/power", "expect_nodes": 64, "min_nodes": 48},
 "levels": [{"above": 0, "allow": 800}, {"above": 520, "allow": 650}, {"above": 580, "allow": 500}]}
```

`expect_nodes` scales the total up for nodes that have not reported, so a
stopped agent does not read as a power saving.

RAPL and `nvidia-smi` do not see fans, power supplies, drives or network
cards. The sum will sit below a PDU reading by a margin that is steady for a
node type; measure it once and pass it as `--overhead` (for example 1.15).
Splitting CPU power by CPU time is an approximation: a job running AVX-512 on
eight cores draws more than one idling in a spin loop on the same eight.

## Removing everything

`wwslurm knode unload` and `wwslurm knode sched-unload` remove the pins under
`/sys/fs/bpf`, and the kernel detaches and frees the programs. Nothing
persists across a reboot unless you start it again.

## Licence

The eBPF programs are GPL-2.0, which the kernel requires of programs that use
its GPL-only helpers.
