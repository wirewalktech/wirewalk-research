// SPDX-License-Identifier: GPL-2.0
/* Network interfaces losing carrier. Fires for administrative down as well;
 * user space ignores interfaces it is told to and collapses repeats. */
#include "wwfault.bpf.h"

char LICENSE[] SEC("license") = "GPL";

SEC("fentry/netif_carrier_off")
int BPF_PROG(ww_carrier_off, struct net_device *dev)
{
	struct ww_fault_ev *ev = fault_new(WW_FAULT_LINK_DOWN);

	if (ev)
		bpf_probe_read_kernel_str(ev->text, sizeof(dev->name), dev->name);
	return 0;
}
