// SPDX-License-Identifier: GPL-2.0
/* EDAC memory errors, from the ras:mc_event tracepoint. */
#include "wwfault.bpf.h"

char LICENSE[] SEC("license") = "GPL";

/* Head of /sys/kernel/tracing/events/ras/mc_event/format. */
struct mc_event_ctx {
	__u64 common;
	__u32 error_type;	/* 0 corrected, 1 uncorrected, 2 deferred, 3 fatal, 4 info */
	__u32 msg_loc;
	__u32 label_loc;
	__u16 error_count;
	__u8 mc_index;
};

SEC("tracepoint/ras/mc_event")
int ww_mc_event(struct mc_event_ctx *ctx)
{
	__u32 type = ctx->error_type;
	__u32 loc = ctx->label_loc;
	struct ww_fault_ev *ev;

	if (type == 4)
		return 0;
	ev = fault_new(type == 0 ? WW_FAULT_MC_CORRECTED : WW_FAULT_MC_UNCORRECTED);
	if (!ev)
		return 0;
	ev->arg = ctx->error_count;
	/* label names the DIMM, e.g. "CPU_SrcID#0_MC#0_Chan#1_DIMM#0" */
	bpf_probe_read_kernel_str(ev->text, sizeof(ev->text), (void *)ctx + (loc & 0xffff));
	return 0;
}
