// SPDX-License-Identifier: GPL-2.0
/*
 * wwstray: find (and optionally stop) user programs running outside a job.
 *
 * Every exec by an ordinary user is checked: is the task inside a Slurm job
 * cgroup? If not it is a stray - a cron job, a systemd --user service, a
 * process started through some login path pam_slurm_adopt does not cover. By
 * default the exec is recorded and allowed. With enforce set it is refused.
 *
 * System accounts (uid below uid_min) and uids in ww_stray_allow are never
 * checked. Root is never checked.
 *
 * Needs CONFIG_BPF_LSM and "bpf" in the kernel's active LSM list.
 */
#include "vmlinux.h"
#include <bpf/bpf_helpers.h>
#include <bpf/bpf_tracing.h>
#include <bpf/bpf_core_read.h>
#include "ww_common.h"

char LICENSE[] SEC("license") = "GPL";

#define EPERM 1

struct {
	__uint(type, BPF_MAP_TYPE_ARRAY);
	__uint(max_entries, 1);
	__type(key, __u32);
	__type(value, struct ww_stray_cfg);
} ww_stray_cfg SEC(".maps");

struct {	/* uids that may run outside jobs (administrators, service owners) */
	__uint(type, BPF_MAP_TYPE_HASH);
	__uint(max_entries, 1024);
	__type(key, __u32);
	__type(value, __u8);
} ww_stray_allow SEC(".maps");

struct {
	__uint(type, BPF_MAP_TYPE_ARRAY);
	__uint(max_entries, WW_EVT_SLOTS);
	__type(key, __u32);
	__type(value, struct ww_stray_ev);
} ww_stray_log SEC(".maps");

struct {
	__uint(type, BPF_MAP_TYPE_ARRAY);
	__uint(max_entries, 1);
	__type(key, __u32);
	__type(value, __u64);
} ww_stray_seq SEC(".maps");

SEC("lsm/bprm_check_security")
int BPF_PROG(ww_stray_exec, struct linux_binprm *bprm, int ret)
{
	__u32 zero = 0, slot, uid;
	struct ww_stray_cfg *cfg;
	struct ww_stray_ev *ev;
	__u64 *seq;

	if (ret)
		return ret;
	cfg = bpf_map_lookup_elem(&ww_stray_cfg, &zero);
	if (!cfg || !cfg->scope_cgid)
		return 0;
	uid = bpf_get_current_uid_gid() & 0xffffffff;
	if (uid < cfg->uid_min || bpf_map_lookup_elem(&ww_stray_allow, &uid))
		return 0;
	if (bpf_get_current_ancestor_cgroup_id(cfg->scope_level) == cfg->scope_cgid)
		return 0;

	seq = bpf_map_lookup_elem(&ww_stray_seq, &zero);
	if (seq) {
		slot = __sync_fetch_and_add(seq, 1) % WW_EVT_SLOTS;
		ev = bpf_map_lookup_elem(&ww_stray_log, &slot);
		if (ev) {
			ev->mono_ns = bpf_ktime_get_ns();
			ev->uid = uid;
			ev->pid = bpf_get_current_pid_tgid() >> 32;
			ev->denied = cfg->enforce;
			bpf_get_current_comm(ev->comm, sizeof(ev->comm));
			bpf_probe_read_kernel_str(ev->file, sizeof(ev->file), BPF_CORE_READ(bprm, filename));
		}
	}
	return cfg->enforce ? -EPERM : 0;
}
