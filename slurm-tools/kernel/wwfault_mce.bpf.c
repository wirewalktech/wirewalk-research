// SPDX-License-Identifier: GPL-2.0
/* x86 machine checks, from the mce:mce_record tracepoint. */
#include "wwfault.bpf.h"

char LICENSE[] SEC("license") = "GPL";

/* Head of /sys/kernel/tracing/events/mce/mce_record/format. wwslurm checks
 * that "status" is at offset 24 on the running kernel before loading this. */
struct mce_record_ctx {
	__u64 common;
	__u64 mcgcap;
	__u64 mcgstatus;
	__u64 status;
};

#define MCI_STATUS_UC (1ULL << 61)

SEC("tracepoint/mce/mce_record")
int ww_mce_record(struct mce_record_ctx *ctx)
{
	__u64 status = ctx->status;
	struct ww_fault_ev *ev;

	ev = fault_new(status & MCI_STATUS_UC ? WW_FAULT_MCE_UNCORRECTED : WW_FAULT_MCE_CORRECTED);
	if (ev)
		ev->arg = status;
	return 0;
}
