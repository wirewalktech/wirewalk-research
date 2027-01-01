/* SPDX-License-Identifier: GPL-2.0 */
/* Shared definitions for the Wirewalk Slurm kernel probes.
 * The struct layouts here are read from user space by wwslurm/kernel.py;
 * change both together.
 */
#ifndef WW_COMMON_H
#define WW_COMMON_H

/* ww_cfg[0]: where Slurm's job cgroups live (cgroup v2).
 * scope_cgid/scope_level identify the directory that holds job_<id>
 * (normally system.slice/slurmstepd.scope, level 2). A task belongs to a job
 * when its ancestor at scope_level is that cgroup; the job is the ancestor one
 * level below. Set from user space after load; zero means "not configured",
 * and the probes then count nothing.
 */
struct ww_cfg {
	__u64 scope_cgid;
	__u32 scope_level;
	__u32 all_fs;		/* 1: count every filesystem, not just ww_fs */
	__u64 ckpt_min_bytes;	/* a closed file this large counts as a checkpoint */
};

struct ww_io_key {
	__u64 cgid;		/* job cgroup id */
	__u64 magic;		/* superblock magic of the filesystem */
};

struct ww_io_val {
	__u64 rbytes;
	__u64 wbytes;
	__u64 rcalls;
	__u64 wcalls;
	__u64 opens;
	__u64 fsyncs;
};

#define WW_NAME_LEN 48

struct ww_wr_val {		/* per open file being written by a job */
	__u64 cgid;
	__u64 bytes;
	char name[WW_NAME_LEN];
};

struct ww_ckpt_val {		/* last checkpoint-sized file a job closed */
	__u64 mono_ns;		/* CLOCK_MONOTONIC at close */
	__u64 bytes;
	__u64 count;
	char name[WW_NAME_LEN];
};

/* Fault log: a ring of the last WW_FAULT_SLOTS events. ww_fault_seq[0] is the
 * number of events ever written; event n lives in slot n % WW_FAULT_SLOTS. */
#define WW_FAULT_SLOTS 256
#define WW_FAULT_TEXT 104

enum ww_fault_kind {
	WW_FAULT_MC_CORRECTED = 1,	/* EDAC memory error, corrected */
	WW_FAULT_MC_UNCORRECTED = 2,	/* EDAC memory error, uncorrected or fatal */
	WW_FAULT_MCE_CORRECTED = 3,	/* machine check, corrected */
	WW_FAULT_MCE_UNCORRECTED = 4,	/* machine check, uncorrected */
	WW_FAULT_CONSOLE = 5,		/* kernel log line (NVIDIA Xid) */
	WW_FAULT_LINK_DOWN = 6,		/* network interface lost carrier */
};

struct ww_fault_ev {
	__u64 mono_ns;
	__u32 kind;
	__u32 cpu;
	__u64 arg;			/* kind-specific: error count, MCi_STATUS, ... */
	char text[WW_FAULT_TEXT];
};

/* Per-job network traffic (wwnet), keyed by job cgroup id. */
struct ww_net_val {
	__u64 rx_bytes;
	__u64 tx_bytes;
	__u64 rx_pkts;
	__u64 tx_pkts;
};

/* wwstray: programs started by ordinary users outside any job. */
struct ww_stray_cfg {
	__u64 scope_cgid;
	__u32 scope_level;
	__u32 enforce;		/* 0: record only. 1: refuse the exec with EPERM */
	__u32 uid_min;		/* uids below this are system accounts and never checked */
	__u32 pad;
};

#define WW_EVT_SLOTS 256	/* ring size for the stray and OOM logs */
#define WW_FILE_LEN 64

struct ww_stray_ev {
	__u64 mono_ns;
	__u32 uid;
	__u32 pid;
	__u32 denied;
	__u32 pad;
	char comm[16];		/* the program doing the exec */
	char file[WW_FILE_LEN];	/* what it tried to run */
};

/* wwoom: what the victim looked like when the OOM killer chose it. */
struct ww_oom_ev {
	__u64 mono_ns;
	__u64 job_cgid;		/* job of the task that hit the limit; 0 outside a job */
	__u32 pid;
	__u32 uid;
	__u64 total_vm_kb;
	__u64 anon_kb;
	__u64 file_kb;
	__u64 shmem_kb;
	char comm[16];
};

#endif
