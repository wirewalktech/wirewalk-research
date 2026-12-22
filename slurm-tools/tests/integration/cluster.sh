#!/bin/bash
# Start a throwaway Slurm cluster on one machine: eight nodes (four with fake
# GPUs), one slurmd per node. Needs a Slurm built with --enable-multiple-slurmd.
#
#   SLURM_PREFIX=/opt/slurm ./cluster.sh up      (EXTRA_CONF / EXTRA_PARTS add config lines)
#   SLURM_PREFIX=/opt/slurm ./cluster.sh down
#
# It uses auth/none and writes slurm.conf under $SLURM_PREFIX/etc. Never point
# it at an installation that runs real work.
set -u
P=${SLURM_PREFIX:?set SLURM_PREFIX to the Slurm install prefix}
T=${WWTEST_DIR:-/tmp/wwslurm-test}
H=$(hostname -s)
export PATH=$P/bin:$P/sbin:$PATH

down() { pkill -x slurmctld; pkill -x slurmd; sleep 1; }

up() {
  down
  rm -rf "$T"; mkdir -p $T/state $T/spool $T/log $T/run $T/dev $P/etc
  for i in 0 1 2 3; do : > $T/dev/gpu$i; done
  cat > $P/etc/slurm.conf <<CONF
ClusterName=wwtest
SlurmctldHost=$H
AuthType=auth/none
CredType=cred/none
SlurmUser=$(id -un)
SlurmctldPort=16817
StateSaveLocation=$T/state
SlurmdSpoolDir=$T/spool/%n
SlurmctldPidFile=$T/run/slurmctld.pid
SlurmdPidFile=$T/run/slurmd.%n.pid
SlurmctldLogFile=$T/log/slurmctld.log
SlurmdLogFile=$T/log/slurmd.%n.log
ProctrackType=proctrack/linuxproc
TaskPlugin=task/none
JobAcctGatherType=jobacct_gather/none
SelectType=select/cons_tres
SelectTypeParameters=CR_Core_Memory
SchedulerType=sched/backfill
SchedulerParameters=bf_interval=5,sched_interval=5
SlurmdParameters=config_overrides
ReturnToService=2
GresTypes=gpu
Licenses=io_gpfs0:100,power_kw:800
MpiDefault=none
${EXTRA_CONF:-}
NodeName=cpu[01-04] NodeHostname=$H Port=17001-17004 CPUs=16 RealMemory=64000 Weight=1
NodeName=gpu[01-04] NodeHostname=$H Port=17011-17014 CPUs=32 RealMemory=128000 Gres=gpu:4 Feature=a100 Weight=1
PartitionName=cpu Nodes=cpu[01-04] Default=YES MaxTime=2-00:00:00 State=UP PriorityTier=1
PartitionName=gpu Nodes=gpu[01-04] MaxTime=2-00:00:00 State=UP PriorityTier=1
${EXTRA_PARTS:-}
CONF
  echo "NodeName=gpu[01-04] Name=gpu File=$T/dev/gpu[0-3]" > $P/etc/gres.conf
  echo "CgroupPlugin=disabled" > $P/etc/cgroup.conf
  slurmctld -c; sleep 2
  for n in cpu01 cpu02 cpu03 cpu04 gpu01 gpu02 gpu03 gpu04; do slurmd -N $n; done
  sleep 4
  [ "$(sinfo -h -N -t idle | wc -l)" -ge 8 ] || { echo "cluster did not come up; see $T/log"; exit 1; }
}

case "${1:-}" in up) up ;; down) down ;; *) echo "usage: $0 up|down"; exit 2 ;; esac
