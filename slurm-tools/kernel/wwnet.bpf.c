// SPDX-License-Identifier: GPL-2.0
/*
 * wwnet: bytes and packets per Slurm job over the kernel network stack.
 *
 * Attached to the cgroup that holds Slurm's job cgroups, so it only ever sees
 * traffic from sockets owned by job tasks. It counts and always lets the
 * packet through.
 *
 * Not seen: RDMA and any other kernel-bypass path (InfiniBand verbs, DPDK).
 * On an InfiniBand cluster this shows IPoIB and Ethernet traffic only.
 */
#include "vmlinux.h"
#include <bpf/bpf_helpers.h>
#include "ww_common.h"

char LICENSE[] SEC("license") = "GPL";

struct {	/* [0] = cgroup level of job_<id> directories */
	__uint(type, BPF_MAP_TYPE_ARRAY);
	__uint(max_entries, 1);
	__type(key, __u32);
	__type(value, __u32);
} ww_net_cfg SEC(".maps");

struct {
	__uint(type, BPF_MAP_TYPE_PERCPU_HASH);
	__uint(max_entries, 8192);
	__type(key, __u64);
	__type(value, struct ww_net_val);
} ww_net SEC(".maps");

static __always_inline struct ww_net_val *slot(struct __sk_buff *skb)
{
	struct ww_net_val zero = {}, *val;
	__u32 k0 = 0, *level;
	__u64 job;

	level = bpf_map_lookup_elem(&ww_net_cfg, &k0);
	if (!level || !*level)
		return NULL;
	job = bpf_skb_ancestor_cgroup_id(skb, *level);
	if (!job)
		return NULL;
	val = bpf_map_lookup_elem(&ww_net, &job);
	if (val)
		return val;
	bpf_map_update_elem(&ww_net, &job, &zero, BPF_NOEXIST);
	return bpf_map_lookup_elem(&ww_net, &job);
}

SEC("cgroup_skb/ingress")
int ww_net_ingress(struct __sk_buff *skb)
{
	struct ww_net_val *val = slot(skb);

	if (val) {
		val->rx_bytes += skb->len;
		val->rx_pkts += 1;
	}
	return 1;
}

SEC("cgroup_skb/egress")
int ww_net_egress(struct __sk_buff *skb)
{
	struct ww_net_val *val = slot(skb);

	if (val) {
		val->tx_bytes += skb->len;
		val->tx_pkts += 1;
	}
	return 1;
}
