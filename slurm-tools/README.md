# Wirewalk Slurm tools

Tools that make a Slurm cluster explain itself, and five scheduling policies
Slurm does not ship with.

| Piece | What it does | How you use it |
|---|---|---|
| **Recorder** | Logs every change to jobs, nodes, partitions, reservations and licenses | `wwslurm record` |
| **Replay** | Shows the cluster as it was at any recorded moment | `wwslurm replay --at=-6h` |
| **Explain** | Says why a job is waiting, as a chain of causes | `wwslurm explain 88213` |
| **What-if** | Tests a drain, a maintenance window or a big submission against the live queue before you do it | `wwslurm whatif --drain 'gpu[01-08]' --until +4h` |
| **Lost-work preemption** | Preempts the job that loses the least work, using checkpoint times | `PreemptType=preempt/lostwork` |
| **Budget governor** | Holds back I/O-heavy or power-hungry jobs when storage is saturated or the site is near its power cap | `wwslurm gov` + `job_submit.lua` |
| **Node trust score** | Ranks nodes by recent faults; steers long jobs to clean nodes | `wwslurm trust --apply` |
| **Job fingerprints** | Recognises a job you ran before; sizes time and memory from history; warns about repeat failures | `wwslurm fp advise job.sh` |
| **Tide controller** | On Slinky, lends idle GPU nodes to inference and takes them back when the queue fills | `wwslurm tide` |
| **Workload table** | Slurm jobs and Kubernetes pods on the same nodes, in one list | `wwslurm workloads` |
| **Kernel probes** | Per-job GPFS/Lustre/NFS I/O and network traffic, automatic checkpoint detection, hardware faults as they happen, OOM forensics, stray-process control, per-job power, and a job-first CPU scheduler | `wwslurm knode` ([`kernel/`](kernel/README.md)) |

Python 3.9 or later, standard library only. The preemption plugin is C and the
job-submit hook is Lua, both built against your Slurm.

## What it has been run on

Read this before you install anything on a cluster people depend on.

| Piece | Verified by |
|---|---|
| Recorder, replay, explain, planner, what-if | Unit tests, plus an end-to-end run on a real Slurm 25.11 controller with eight nodes (one host, one `slurmd` per node, four nodes with GPUs). Planned start times matched Slurm's own backfill estimates within one minute. |
| Lost-work preemption plugin | Compiled against Slurm 25.11 and loaded by `slurmctld`. In a side-by-side test the stock plugin requeued jobs 1 and 2; `preempt/lostwork` requeued the two jobs that had just checkpointed, whichever two those were. Tested with partition-tier preemption; the QOS path is the stock `preempt/qos` logic and was not exercised (the test cluster had no accounting database). |
| Budget governor and `job_submit.lua` | End-to-end on the same cluster: jobs were tagged, held with reason `Licenses` under pressure, and released after the configured calm period. The latency probe was run on a local filesystem. The `mmpmon` probe is tested against the documented `fs_io_s` output format, not a live GPFS cluster. |
| Node trust score | Scoring is unit-tested; applying weights and features was run on the test cluster, and a job asking for `ww_trusted` avoided the suspect node. Log patterns are tested against sample kernel lines. |
| Job fingerprints | Unit-tested, including parsing of `sacct -P` output. Not yet run against a live `slurmdbd`. The memory-shrink command uses the running-job memory update added in Slurm 26.05 and has not been run on 26.05. |
| Tide controller, workload table | Decision logic is unit-tested. Not yet run against a Kubernetes cluster. |
| Kernel probes (`kernel/`) | The eBPF programs compile clean but have never been loaded into a kernel; the build environment refuses the `bpf()` call. Their user-space side is unit-tested. Run `kernel/selftest.sh` on one node first. |

None of this has run on a production cluster yet. Start with the recorder and
`explain`, which only read. Everything that changes cluster state prints the
commands it would run and does nothing until you add `--apply`.

Run the checks yourself:

```sh
python3 -m pytest                                   # 77 unit tests, a few seconds
SLURM_PREFIX=/opt/slurm tests/integration/run.sh    # 19 end-to-end checks, about five minutes
```

The integration script starts its own throwaway controller with `auth/none`
and overwrites `slurm.conf` under `SLURM_PREFIX`. Point it at a scratch build,
never at an installation that runs real work.

## Install

```sh
git clone https://github.com/wirewalktech/wirewalk-research
cd wirewalk-research/slurm-tools
pip install .          # installs the wwslurm command
```

Or run it in place with `python3 -m wwslurm`. It needs `scontrol` on the path
and a Slurm new enough to print JSON (`scontrol show jobs --json`, 23.02 or
later; tested on 25.11).

## Recorder and replay

Start the recorder on a host that can reach the controller. It polls, compares
with the last state it saw, and writes only what changed.

```sh
export WWSLURM_DB=/var/lib/wwslurm/events.db
wwslurm record --interval 15 --keep-days 90
```

A systemd unit is in [`docs/wwslurm-recorder.service`](docs/wwslurm-recorder.service).
On the test cluster an idle poll wrote nothing and a busy one wrote a few
rows; size the disk from your own change rate after a day.

```console
$ wwslurm replay --at="2026-12-22 10:18:56"
Cluster state at 2026-12-22 10:18:56 (recorded 2026-12-22 10:18:42 to 2026-12-22 10:18:56, 2 samples)

Nodes
  IDLE                      4  cpu[01-04]
  IDLE+DRAIN                1  gpu04
  MIXED+PLANNED             3  gpu[01-03]

Jobs
  JOBID     USER      PART    STATE      REASON                  N GPU  NODES/START
  1         root      gpu     RUNNING    None                    2   8  gpu[01-02]
  2         root      gpu     RUNNING    None                    1   4  gpu03
  3         root      gpu     PENDING    Resources               3  12
  4         root      gpu     PENDING    Priority                1   4

$ wwslurm replay --events --kind nodes --since=-1h
2026-12-22 10:18:56  node        gpu04        state_flags: [] -> ["DRAIN"]
2026-12-22 10:18:56  node        gpu04        reason:  -> Xid 79 on GPU 2

$ wwslurm history job 3
```

Times can be ISO (`2026-12-22T02:00`), epoch seconds, or offsets. Write
offsets with an equals sign so the shell does not read them as options:
`--at=-2h`.

## Explain

```console
$ wwslurm explain 4
Job 4 (ablation) by root: PENDING, asks for 1 node(s), 1 CPU(s), 4 GPU(s), limit 2h00m, partition gpu.
Waiting 8s. Slurm reason: Priority. Higher-priority jobs are ahead of this one.
Partition gpu has 4 node(s). 3 can run this job (0 have room right now, 3 are busy).
  1 out of service, IDLE+DRAIN (Xid 79 on GPU 2): gpu04
Planned start: 2026-12-22 11:48:44 (in 1h29m) on gpu03.
  It starts when job 2 (root, running, reaches its limit 2026-12-22 11:48:44) releases gpu03.
Priority is not the cause: even first in line it would wait for those resources.
```

It reads the live controller by default. Add `--at=<time>` to explain a job as
of a recorded moment, or `--snapshot file.json` to work from a saved state.
`--json` gives the same content as data.

What it covers: holds, begin times, dependencies, partition state and limits,
down and drained nodes with their reasons, node shape and feature mismatches,
reservations, licenses, and the split between "waiting for resources" and
"waiting behind higher-priority jobs". For accounting limits (`QOSMax*`,
`AssocGrp*` and the rest) it names the limit and the running work counted
against it, but the start estimate assumes the limit clears.

## What-if

```console
$ wwslurm whatif --drain 'gpu[01-02]' --start +3h --until +7h
Planned 2 pending job(s) from state at 2026-12-22 10:18:56.
Delayed: 1   sooner: 0   can no longer be placed: 0
Median delay 3h00m, worst 3h00m, 9.0 node-hours pushed back.
Running job 1 holds gpu[01-02] until 2026-12-22 14:18:44, past the start of the drain window.

  JOBID     USER        N  WAS                 NOW                 CHANGE
  3         root        3  2026-12-22 14:18:44 2026-12-22 17:18:56 +3h00m

$ wwslurm whatif --resume gpu04
Delayed: 0   sooner: 1   can no longer be placed: 0
  4         root        1  2026-12-22 11:48:44 2026-12-22 10:18:56 -1h29m
```

Changes you can test, alone or together:

| Flag | Meaning |
|---|---|
| `--drain NODES [--start T] [--until T]` | Take nodes out for a window (default: from now, open-ended) |
| `--resume NODES` | Return drained or down nodes to service |
| `--add-nodes 'gpu[09-16]:like=gpu01'` | New nodes copied from an existing one |
| `--submit partition=gpu,nodes=4,gpus=16,time=12h,priority=top` | A job that does not exist yet (`priority=last` by default) |
| `--cancel JOBID` | Remove a job |
| `--priority JOBID=N` | Change a job's priority (`0` holds it) |
| `--scenario file.json` | All of the above in a file; see [`docs/scenario.json`](docs/scenario.json) |

For change control, `--fail-over 2h` makes the command exit with status 2 when
any job slips more than two hours or can no longer be placed. Save a snapshot
(`wwslurm snapshot -o queue.json`) and run the check in CI against it.

### How far to trust the forecast

The planner places pending jobs in priority order on a per-node timeline and
assumes every job runs to its time limit, as Slurm's backfill does. It models
nodes, CPUs, memory, GPUs, partitions and their tiers, features, required and
excluded nodes, reservations, licenses, dependencies, begin times and holds.

It does not model association or QOS limits, fair-share changes during the
plan, preemption, topology, or per-node differences in how a multi-node job's
CPUs are split. Jobs usually finish before their limit, so real starts are
earlier than any limit-based forecast, Slurm's included. Use it to compare
two scenarios, which share the same bias.

One deliberate difference: Slurm's estimate gives no slot to a job still
waiting on a dependency. The planner does, once the job it depends on has a
planned end.

Planning 1,000 pending jobs on 500 nodes took about 9 seconds on a two-core
machine; 2,000 on 1,000 nodes took about 38. `--depth` limits how many
pending jobs are planned (default 1000).

## Lost-work preemption

Stock Slurm picks preemption victims by QOS or partition tier and then by job
size, or youngest first. Neither knows that one job checkpointed thirty
seconds ago and another has not saved anything in nine hours.

`preempt/lostwork` keeps the stock rules for who may preempt whom (QOS when
both jobs have one and the preemptor's QOS lists the other, otherwise
partition `PriorityTier`). It changes the order: within a tier, the job that
loses the fewest node-minutes goes first. Lost work is the time since the last
reported checkpoint, or since the job started if it never reported one, times
its node count.

Build and install, using a configured source tree of the Slurm version your
controller runs:

```sh
cd plugins/preempt_lostwork
make SLURM_SRC=/path/to/slurm-25.11.x
sudo make install PLUGIN_DIR=$(scontrol show config | awk '/^PluginDir/{print $3}')
```

```
# slurm.conf
PreemptType=preempt/lostwork
PreemptMode=REQUEUE
```

Leave `PreemptParameters=youngest_first` unset; it bypasses the plugin's
ordering. Restart `slurmctld` after changing `PreemptType`.

Jobs report a checkpoint right after writing one:

```sh
wwslurm ckpt        # inside the job; keeps any existing comment text
# or, with no Python on the node:
scontrol update JobId=$SLURM_JOB_ID Comment="ckpt=$(date +%s)"
```

The plugin reads `ckpt=<unix time>` from the job's comment or extra field. A
mark from before the current run started, or from the future, is ignored. A
job that never reports is treated as losing everything since it started, so
jobs that checkpoint are preferred as victims and lose little, and jobs that
do not are protected only by being expensive to kill. Tell users that
reporting a checkpoint makes them a likelier victim and a cheaper one.

Because the plugin is derived from Slurm's own preempt plugins, it is licensed
GPL-2.0-or-later.

## Budget governor: storage back-pressure and power

Slurm already makes jobs wait for a counted resource: licenses. The governor
turns a measurement into the number of tokens that may be in use, and
withholds the rest with a license-only reservation that it grows and shrinks.

```
# slurm.conf
Licenses=io_gpfs0:100,power_kw:800
JobSubmitPlugins=lua
```

Copy [`plugins/job_submit/job_submit.lua`](plugins/job_submit/job_submit.lua)
to the directory that holds `slurm.conf` and edit the two tables at the top.
It attaches tokens at submit time:

- **Power.** Jobs in the listed partitions carry their estimated draw:
  `nodes x node_kw + gpus x gpu_kw`, rounded up. Set the two constants from
  your own PDU readings.
- **Storage.** A job carries I/O tokens when the user says so
  (`--comment io=heavy`, `io=light`, `io=25`, or `io=none` to opt out) or when
  its partition has a default.

The governor config ([`docs/governor.json`](docs/governor.json)):

```json
{"interval": 30, "budgets": [
  {"name": "gpfs0-io", "license": "io_gpfs0", "total": 100, "calm": 4, "ramp": 20,
   "probe": {"type": "latency", "path": "/gpfs/gpfs0/.wwslurm"},
   "levels": [{"above": 0, "allow": 100}, {"above": 50, "allow": 60}, {"above": 200, "allow": 20}]},
  {"name": "site-power", "license": "power_kw", "total": 800, "direct": true,
   "probe": {"type": "schedule", "file": "/etc/wwslurm/power-cap.csv", "default": 800}}
]}
```

```sh
wwslurm gov /etc/wwslurm/governor.json            # print what it would do
wwslurm gov /etc/wwslurm/governor.json --apply --loop
```

Probes: `latency` (milliseconds to write, fsync, stat and remove a 1 MB file),
`mmpmon` (MB/s on one GPFS filesystem from `fs_io_s`), `command` (first number
a command prints), `file`, `schedule` (hour-of-week table) and `fixed`.

Behaviour worth knowing:

- Tightening is immediate. Loosening waits for `calm` good samples in a row,
  then opens by at most `ramp` tokens per step.
- The allowance counts running jobs. With 20 tokens allowed and 10 in use, a
  10-token job starts and a 15-token job waits with reason `Licenses`.
- Running jobs are never touched. The governor only decides what starts.
- If a probe fails, the governor holds its current position.
- The reservation is named `wwgov_<license>` and lasts one year from creation;
  delete it by hand to reopen everything at once.
- The power figure is an estimate attached at submit time, not a meter
  reading. It caps what Slurm starts; it is not a safety system.

## Node trust score

Every fault takes points off a node's score, weighted by severity, and each
fault's effect halves every 14 days. Faults come from the recorder (nodes
going down, drains, jobs ending `NODE_FAIL`), from kernel logs (NVIDIA Xid,
EDAC memory errors, link drops, thermal throttling) and from any JSON-lines
feed you already have.

```console
$ wwslurm trust --events /var/lib/wwslurm/faults.jsonl --log gpu01=/var/log/remote/gpu01/kern.log
  NODE           SCORE  TIER          FAULTS  WORST           BACK TO TRUSTED
  gpu01           22.3  ww_suspect         3  xid_fatal       38.5 clean days
  gpu02           51.3  ww_probation       1  xid_fatal       22.1 clean days
  gpu03           78.1  ww_probation       1  xid_fatal       2.1 clean days
  gpu04           96.7  ww_trusted         1  ecc_corrected   now
```

`--apply` pushes the tier into Slurm two ways: a node weight (trusted 0,
probation +500, suspect +5000, so the scheduler fills clean nodes first) and
a feature (`ww_trusted`, `ww_probation`, `ww_suspect`). A week-long training
run asks for `--constraint=ww_trusted`. Short, requeueable work can ask for
`--prefer=ww_probation` and soak-test the rest.

Features and weights set with `scontrol` do not survive a controller
reconfigure, so run `wwslurm trust --apply` from a timer. The default fault
weights rank faults sensibly but are not a measured failure model; tune them
against your own return-to-service history.

## Job fingerprints

```sh
wwslurm fp ingest --since now-30days      # nightly: pull finished jobs from sacct
wwslurm fp advise train.sh                # before submitting
```

For a script with twelve earlier runs in the history (nine completed, then
three resubmitted with too little memory), the advice reads:

```
12 earlier run(s) (exact match): 9 COMPLETED, 3 OUT_OF_MEMORY
Completed runs took up to 01:06:40 (95th percentile 01:06:04). Suggested --time=01:25:00 (you asked for 08:00:00).
Peak memory across completed runs was 22000 MB. Suggested --mem=26624M (you asked for 65536M).
WARNING: 3 of the last 5 runs ran out of memory, typically 14 min in. The largest memory request that still failed was 16384 MB.
```

The fingerprint is a hash of the script with `#SBATCH` lines, comments and
blank lines removed, plus the user. A second, looser hash ignores numbers so
a parameter sweep shares one history. Scripts come from `sacct -B` (needs
`AccountingStoreFlags=job_script`) or a directory you fill from a prolog
(`--scripts-dir`, one file per job id). Without scripts it falls back to user
plus job name.

It gives no time or memory suggestion until three runs have completed, and it
never suggests a memory request at or below one that already ran out.

`wwslurm fp shrink` lists running jobs that hold far more memory than their
history has ever used and prints the `scontrol update job=<id> MinMemoryNode=`
command to release it. That update needs Slurm 26.05 or later.

## Slinky: tide controller and workload table

For clusters running the Slinky slurm-operator, where Slurm compute nodes are
pods in a NodeSet. The NodeSet must be in StatefulSet mode, which is the mode
where `replicas` applies.

```json
{"partition": "gpu", "pool": 16, "slurm_min": 4, "inference_min": 2, "inference_max": 8,
 "headroom": 1, "step": 2, "cooldown": 600, "interval": 60,
 "nodeset": "gpu", "slurm_namespace": "slurm",
 "inference_deployment": "llm-serve", "inference_namespace": "serving"}
```

```sh
wwslurm tide /etc/wwslurm/tide.json --loop            # prints decisions
wwslurm tide /etc/wwslurm/tide.json --loop --apply    # runs kubectl scale
```

Slurm gets nodes back as soon as jobs are waiting. Nodes go to inference only
when they are idle, at most `step` at a time, and no sooner than `cooldown`
seconds after the last move. It never asks for a node that is running a job.
When it grows Slurm it scales inference down first; when it shrinks Slurm it
scales the NodeSet first.

`wwslurm workloads` joins running Slurm jobs with `kubectl get pods -A` by
node, so one table shows what is using each GPU node, whichever scheduler
put it there.

## Files

```
wwslurm/            the Python package
kernel/             eBPF programs, Makefile and selftest.sh for the kernel probes
plugins/preempt_lostwork/   C plugin and Makefile
plugins/job_submit/         job_submit.lua
tests/              unit tests; tests/data holds JSON captured from Slurm 25.11
tests/integration/  cluster.sh (throwaway cluster) and run.sh (end-to-end checks)
docs/               config files and the systemd unit
```

Questions and site-specific work: sales@wirewalk.com.
