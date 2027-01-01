# Build the Wirewalk Slurm kernel probes (CO-RE eBPF objects).
#
#   make vmlinux.h      # once per build host: types of the running kernel
#   make                # wwjob, wwfault_*, wwnet, wwstray, wwoom
#   make sched SCX_INC=/path/to/scx/scheds/include    # wwsched (sched_ext)
#
# Needs clang 14+, bpftool and libbpf headers (libbpf-devel / libbpf-dev).
# The objects are portable across kernels with BTF; build once, copy to nodes.
CLANG ?= clang
BPFTOOL ?= bpftool
ARCH ?= $(shell uname -m | sed 's/x86_64/x86/; s/aarch64/arm64/')
VMLINUX_DIR ?= .
LIBBPF_INC ?= /usr/include
SCX_INC ?=
CFLAGS_BPF = -g -O2 -Wall -Werror -target bpf -mcpu=v3 -D__TARGET_ARCH_$(ARCH) \
	-I$(VMLINUX_DIR) -I$(LIBBPF_INC) -I.

OBJS = wwjob.bpf.o wwfault_mc.bpf.o wwfault_mce.bpf.o wwfault_console.bpf.o wwfault_link.bpf.o \
	wwnet.bpf.o wwstray.bpf.o wwoom.bpf.o

all: $(OBJS)

sched: wwsched.bpf.o

vmlinux.h:
	$(BPFTOOL) btf dump file /sys/kernel/btf/vmlinux format c > $@

wwsched.bpf.o: wwsched.bpf.c ww_common.h
	@test -n "$(SCX_INC)" || { echo "set SCX_INC to the sched_ext scheds/include directory"; exit 1; }
	$(CLANG) $(CFLAGS_BPF) -I$(SCX_INC) -c $< -o $@

%.bpf.o: %.bpf.c ww_common.h wwfault.bpf.h
	$(CLANG) $(CFLAGS_BPF) -c $< -o $@

clean:
	rm -f *.bpf.o

.PHONY: all sched clean
