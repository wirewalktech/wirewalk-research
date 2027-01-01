// SPDX-License-Identifier: GPL-2.0
/*
 * wwoom: record what an OOM victim looked like at the moment it was chosen.
 *
 * Slurm reports OUT_OF_MEMORY and little else. The kernel knows how much of
 * the victim's memory was anonymous, file-backed and shared at that instant,
 * which separates "the job needs more memory" from "the job filled /dev/shm"
 * and "the page cache was charged to the job".
 */
#include "vmlinux.h"
#include <bpf/bpf_helpers.h>
#include "ww_common.h"

char LICENSE[] SEC("license") = "GPL";

/* /sys/kernel/tracing/events/oom/mark_victim/format, kernels 6.8 and later.
 * wwslurm checks these offsets on the running kernel before loading. */
struct mark_victim_ctx {
	__u64 common;
	__s32 pid;
	__u32 comm_loc;
	__u64 total_vm;		/* kB */
	__u64 anon_rss;		/* kB */
	__u64 file_rss;		/* kB */
	__u64 shmem_rss;	/* kB */
	__u32 uid;
};

struct {	/* same layout as wwjob's ww_cfg */
	__uint(type, BPF_MAP_TYPE_ARRAY);
	__uint(max_entries, 1);
	__type(key, __u32);
	__type(value, struct ww_cfg);
} ww_oom_cfg SEC(".maps");

struct {
	__uint(type, BPF_MAP_TYPE_ARRAY);
	__uint(max_entries, WW_EVT_SLOTS);
	__type(key, __u32);
	__type(value, struct ww_oom_ev);
} ww_oom_log SEC(".maps");

struct {
	__uint(type, BPF_MAP_TYPE_ARRAY);
	__uint(max_entries, 1);
	__type(key, __u32);
	__type(value, __u64);
} ww_oom_seq SEC(".maps");

SEC("tracepoint/oom/mark_victim")
int ww_mark_victim(struct mark_victim_ctx *ctx)
{
	__u32 zero = 0, slot, loc = ctx->comm_loc;
	struct ww_cfg *cfg;
	struct ww_oom_ev *ev;
	__u64 *seq;

	seq = bpf_map_lookup_elem(&ww_oom_seq, &zero);
	if (!seq)
		return 0;
	slot = __sync_fetch_and_add(seq, 1) % WW_EVT_SLOTS;
	ev = bpf_map_lookup_elem(&ww_oom_log, &slot);
	if (!ev)
		return 0;
	ev->mono_ns = bpf_ktime_get_ns();
	ev->pid = ctx->pid;
	ev->uid = ctx->uid;
	ev->total_vm_kb = ctx->total_vm;
	ev->anon_kb = ctx->anon_rss;
	ev->file_kb = ctx->file_rss;
	ev->shmem_kb = ctx->shmem_rss;
	bpf_probe_read_kernel_str(ev->comm, sizeof(ev->comm), (void *)ctx + (loc & 0xffff));
	/* A cgroup OOM is raised by a task charging memory inside the limited
	 * cgroup, so the current task's job is the job that ran out. */
	ev->job_cgid = 0;
	cfg = bpf_map_lookup_elem(&ww_oom_cfg, &zero);
	if (cfg && cfg->scope_cgid &&
	    bpf_get_current_ancestor_cgroup_id(cfg->scope_level) == cfg->scope_cgid)
		ev->job_cgid = bpf_get_current_ancestor_cgroup_id(cfg->scope_level + 1);
	return 0;
}
