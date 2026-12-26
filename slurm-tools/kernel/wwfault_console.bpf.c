// SPDX-License-Identifier: GPL-2.0
/* NVIDIA Xid reports. The proprietary driver only announces them in the
 * kernel log, so watch the console tracepoint for lines that begin
 * "NVRM: Xid" and keep the start of the line for user space to parse. */
#include "wwfault.bpf.h"

char LICENSE[] SEC("license") = "GPL";

struct console_ctx {
	__u64 common;
	__u32 msg_loc;
};

SEC("tracepoint/printk/console")
int ww_console(struct console_ctx *ctx)
{
	const char want[] = "NVRM: Xid";
	char head[sizeof(want)] = {};
	__u32 loc = ctx->msg_loc;
	void *msg = (void *)ctx + (loc & 0xffff);
	struct ww_fault_ev *ev;
	int i;

	if ((loc >> 16) < sizeof(want) - 1)
		return 0;
	if (bpf_probe_read_kernel(head, sizeof(want) - 1, msg))
		return 0;
	for (i = 0; i < sizeof(want) - 1; i++)
		if (head[i] != want[i])
			return 0;
	ev = fault_new(WW_FAULT_CONSOLE);
	if (ev)
		bpf_probe_read_kernel_str(ev->text, sizeof(ev->text), msg);
	return 0;
}
