/* SPDX-License-Identifier: GPL-2.0 */
/* Fault log shared by the wwfault_* programs. The maps are pinned by name, so
 * every program that loads writes into the same log. */
#ifndef WWFAULT_BPF_H
#define WWFAULT_BPF_H

#include "vmlinux.h"
#include <bpf/bpf_helpers.h>
#include <bpf/bpf_tracing.h>
#include <bpf/bpf_core_read.h>
#include "ww_common.h"

struct {
	__uint(type, BPF_MAP_TYPE_ARRAY);
	__uint(max_entries, WW_FAULT_SLOTS);
	__type(key, __u32);
	__type(value, struct ww_fault_ev);
	__uint(pinning, LIBBPF_PIN_BY_NAME);
} ww_fault_log SEC(".maps");

struct {
	__uint(type, BPF_MAP_TYPE_ARRAY);
	__uint(max_entries, 1);
	__type(key, __u32);
	__type(value, __u64);
	__uint(pinning, LIBBPF_PIN_BY_NAME);
} ww_fault_seq SEC(".maps");

/* Claim the next slot. The caller fills ->arg and ->text. */
static __always_inline struct ww_fault_ev *fault_new(__u32 kind)
{
	__u32 zero = 0, slot;
	struct ww_fault_ev *ev;
	__u64 *seq;

	seq = bpf_map_lookup_elem(&ww_fault_seq, &zero);
	if (!seq)
		return NULL;
	slot = __sync_fetch_and_add(seq, 1) % WW_FAULT_SLOTS;
	ev = bpf_map_lookup_elem(&ww_fault_log, &slot);
	if (!ev)
		return NULL;
	ev->mono_ns = bpf_ktime_get_ns();
	ev->kind = kind;
	ev->cpu = bpf_get_smp_processor_id();
	ev->arg = 0;
	ev->text[0] = 0;
	return ev;
}

#endif
