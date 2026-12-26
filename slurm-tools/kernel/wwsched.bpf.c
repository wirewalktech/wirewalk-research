// SPDX-License-Identifier: GPL-2.0
/*
 * wwsched: a job-first CPU scheduler for Slurm compute nodes (sched_ext).
 *
 * Tasks inside a Slurm job cgroup always run ahead of everything else on the
 * node. System daemons run when a CPU has no job task to run, get a short
 * slice, and are preempted the moment a job task wakes on their CPU. A
 * starvation guard still gives system work a turn at a fixed interval so the
 * node stays manageable under a fully loaded job.
 *
 * Slurm's CPU binding is respected as is: sched_ext never runs a task outside
 * its allowed CPUs, so ranks stay on the cores Slurm gave them.
 *
 * If this scheduler misbehaves or stalls a task, the kernel ejects it and
 * falls back to the default scheduler. Needs CONFIG_SCHED_CLASS_EXT (6.12+)
 * and, to tell jobs apart, CONFIG_EXT_GROUP_SCHED.
 */
#include <scx/common.bpf.h>
#include <scx/compat.bpf.h>
#include "ww_common.h"

char _license[] SEC("license") = "GPL";

UEI_DEFINE(uei);

#define DSQ_JOB		0
#define DSQ_SYS		1
#define TIER_SYS	1
#define TIER_JOB	2
#define SLICE_SYS_NS	(2ULL * 1000 * 1000)	/* 2 ms */
#define SYS_EVERY	16			/* every 16th dispatch serves system work first */
#define PF_KTHREAD	0x00200000

enum { ST_JOB_ENQ, ST_SYS_ENQ, ST_KICK, ST_GUARD, ST_NR };

struct {	/* same layout as wwjob's ww_cfg; set from user space after load */
	__uint(type, BPF_MAP_TYPE_ARRAY);
	__uint(max_entries, 1);
	__type(key, u32);
	__type(value, struct ww_cfg);
} ww_sched_cfg SEC(".maps");

struct task_ctx {
	u64 seen_scope;		/* scope_cgid this classification was made under */
	u32 tier;
};

struct {
	__uint(type, BPF_MAP_TYPE_TASK_STORAGE);
	__uint(map_flags, BPF_F_NO_PREALLOC);
	__type(key, int);
	__type(value, struct task_ctx);
} ww_task SEC(".maps");

struct cpu_ctx {
	u32 running_tier;
	u32 ndispatch;
};

struct {
	__uint(type, BPF_MAP_TYPE_PERCPU_ARRAY);
	__uint(max_entries, 1);
	__type(key, u32);
	__type(value, struct cpu_ctx);
} ww_cpu SEC(".maps");

struct {	/* running_tier per CPU, readable from other CPUs */
	__uint(type, BPF_MAP_TYPE_ARRAY);
	__uint(max_entries, 4096);
	__type(key, u32);
	__type(value, u32);
} ww_cpu_tier SEC(".maps");

struct {
	__uint(type, BPF_MAP_TYPE_PERCPU_ARRAY);
	__uint(max_entries, ST_NR);
	__type(key, u32);
	__type(value, u64);
} ww_sched_stats SEC(".maps");

static __always_inline void stat_inc(u32 idx)
{
	u64 *cnt = bpf_map_lookup_elem(&ww_sched_stats, &idx);

	if (cnt)
		(*cnt)++;
}

/* Is @p inside a Slurm job cgroup? */
static u32 classify(struct task_struct *p, const struct ww_cfg *cfg)
{
	struct cgroup *cgrp, *anc;
	u32 tier = TIER_SYS;

	if (!cfg || !cfg->scope_cgid)
		return TIER_SYS;
	cgrp = scx_bpf_task_cgroup(p);
	if (!cgrp)
		return TIER_SYS;
	if (cgrp->level > (int)cfg->scope_level) {
		anc = bpf_cgroup_ancestor(cgrp, cfg->scope_level);
		if (anc) {
			if (anc->kn->id == cfg->scope_cgid)
				tier = TIER_JOB;
			bpf_cgroup_release(anc);
		}
	}
	bpf_cgroup_release(cgrp);
	return tier;
}

static u32 task_tier(struct task_struct *p)
{
	u32 zero = 0;
	struct ww_cfg *cfg = bpf_map_lookup_elem(&ww_sched_cfg, &zero);
	struct task_ctx *tc = bpf_task_storage_get(&ww_task, p, 0, 0);
	u64 scope = cfg ? cfg->scope_cgid : 0;
	u32 tier;

	if (tc && tc->tier && tc->seen_scope == scope)
		return tc->tier;
	tier = classify(p, cfg);
	if (tc) {
		tc->tier = tier;
		tc->seen_scope = scope;
	}
	return tier;
}

s32 BPF_STRUCT_OPS(wwsched_select_cpu, struct task_struct *p, s32 prev_cpu, u64 wake_flags)
{
	bool is_idle = false;
	s32 cpu;

	cpu = scx_bpf_select_cpu_dfl(p, prev_cpu, wake_flags, &is_idle);
	if (is_idle)
		scx_bpf_dsq_insert(p, SCX_DSQ_LOCAL, SCX_SLICE_DFL, 0);
	return cpu;
}

void BPF_STRUCT_OPS(wwsched_enqueue, struct task_struct *p, u64 enq_flags)
{
	u32 cpu, *running;

	/* Per-CPU kernel threads do housekeeping the CPU cannot go without. */
	if ((p->flags & PF_KTHREAD) && p->nr_cpus_allowed == 1) {
		scx_bpf_dsq_insert(p, SCX_DSQ_LOCAL, SCX_SLICE_DFL, enq_flags);
		return;
	}

	if (task_tier(p) != TIER_JOB) {
		stat_inc(ST_SYS_ENQ);
		scx_bpf_dsq_insert(p, DSQ_SYS, SLICE_SYS_NS, enq_flags);
		return;
	}

	stat_inc(ST_JOB_ENQ);
	scx_bpf_dsq_insert(p, DSQ_JOB, SCX_SLICE_DFL, enq_flags);

	/* If a system task holds the CPU this job task last ran on, take it back now. */
	cpu = scx_bpf_task_cpu(p);
	running = bpf_map_lookup_elem(&ww_cpu_tier, &cpu);
	if (running && *running == TIER_SYS) {
		stat_inc(ST_KICK);
		scx_bpf_kick_cpu(cpu, SCX_KICK_PREEMPT);
	}
}

void BPF_STRUCT_OPS(wwsched_dispatch, s32 cpu, struct task_struct *prev)
{
	u32 zero = 0;
	struct cpu_ctx *cc = bpf_map_lookup_elem(&ww_cpu, &zero);

	if (cc && (++cc->ndispatch % SYS_EVERY) == 0 && scx_bpf_dsq_move_to_local(DSQ_SYS, 0)) {
		stat_inc(ST_GUARD);
		return;
	}
	if (scx_bpf_dsq_move_to_local(DSQ_JOB, 0))
		return;
	scx_bpf_dsq_move_to_local(DSQ_SYS, 0);
}

void BPF_STRUCT_OPS(wwsched_running, struct task_struct *p)
{
	u32 cpu = scx_bpf_task_cpu(p);
	u32 *running = bpf_map_lookup_elem(&ww_cpu_tier, &cpu);

	if (running)
		*running = task_tier(p);
}

void BPF_STRUCT_OPS(wwsched_stopping, struct task_struct *p, bool runnable)
{
	u32 cpu = scx_bpf_task_cpu(p);
	u32 *running = bpf_map_lookup_elem(&ww_cpu_tier, &cpu);

	if (running)
		*running = 0;
}

s32 BPF_STRUCT_OPS(wwsched_init_task, struct task_struct *p, struct scx_init_task_args *args)
{
	if (!bpf_task_storage_get(&ww_task, p, 0, BPF_LOCAL_STORAGE_GET_F_CREATE))
		return -ENOMEM;
	return 0;
}

/* The task changed cgroup: forget what we decided about it. */
void BPF_STRUCT_OPS(wwsched_cgroup_move, struct task_struct *p, struct cgroup *from, struct cgroup *to)
{
	struct task_ctx *tc = bpf_task_storage_get(&ww_task, p, 0, 0);

	if (tc)
		tc->tier = 0;
}

s32 BPF_STRUCT_OPS_SLEEPABLE(wwsched_init)
{
	s32 ret;

	ret = scx_bpf_create_dsq(DSQ_JOB, -1);
	if (ret)
		return ret;
	return scx_bpf_create_dsq(DSQ_SYS, -1);
}

void BPF_STRUCT_OPS(wwsched_exit, struct scx_exit_info *ei)
{
	UEI_RECORD(uei, ei);
}

SCX_OPS_DEFINE(wwsched_ops,
	       .select_cpu	= (void *)wwsched_select_cpu,
	       .enqueue		= (void *)wwsched_enqueue,
	       .dispatch	= (void *)wwsched_dispatch,
	       .running		= (void *)wwsched_running,
	       .stopping	= (void *)wwsched_stopping,
	       .init_task	= (void *)wwsched_init_task,
	       .cgroup_move	= (void *)wwsched_cgroup_move,
	       .init		= (void *)wwsched_init,
	       .exit		= (void *)wwsched_exit,
	       .timeout_ms	= 5000,
	       .name		= "wwsched");
