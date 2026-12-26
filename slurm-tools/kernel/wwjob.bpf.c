// SPDX-License-Identifier: GPL-2.0
/*
 * wwjob: per-job filesystem I/O accounting and checkpoint detection.
 *
 * Counts read/write bytes and calls, opens and fsyncs per Slurm job and per
 * filesystem type, including network filesystems (GPFS, Lustre, NFS) that the
 * cgroup v2 io controller cannot see. It also notices when a job closes a
 * large file it has just written, which is what a checkpoint looks like from
 * the kernel.
 *
 * Seen: the read()/write() syscall family (they all go through vfs_read and
 * vfs_write). Not seen: mmap I/O, io_uring, splice/sendfile.
 *
 * Needs cgroup v2, BTF and fentry/fexit support (kernel 5.5 or later).
 */
#include "vmlinux.h"
#include <bpf/bpf_helpers.h>
#include <bpf/bpf_tracing.h>
#include <bpf/bpf_core_read.h>
#include "ww_common.h"

char LICENSE[] SEC("license") = "GPL";

#define S_IFMT  00170000
#define S_IFREG 0100000

struct {
	__uint(type, BPF_MAP_TYPE_ARRAY);
	__uint(max_entries, 1);
	__type(key, __u32);
	__type(value, struct ww_cfg);
} ww_cfg SEC(".maps");

struct {	/* filesystems to count, by superblock magic */
	__uint(type, BPF_MAP_TYPE_HASH);
	__uint(max_entries, 64);
	__type(key, __u64);
	__type(value, __u8);
} ww_fs SEC(".maps");

struct {
	__uint(type, BPF_MAP_TYPE_PERCPU_HASH);
	__uint(max_entries, 16384);
	__type(key, struct ww_io_key);
	__type(value, struct ww_io_val);
} ww_io SEC(".maps");

struct {	/* files currently being written, keyed by struct file address */
	__uint(type, BPF_MAP_TYPE_LRU_HASH);
	__uint(max_entries, 65536);
	__type(key, __u64);
	__type(value, struct ww_wr_val);
} ww_wr SEC(".maps");

struct {
	__uint(type, BPF_MAP_TYPE_HASH);
	__uint(max_entries, 8192);
	__type(key, __u64);
	__type(value, struct ww_ckpt_val);
} ww_ckpt SEC(".maps");

static __always_inline struct ww_cfg *cfg_get(void)
{
	__u32 zero = 0;

	return bpf_map_lookup_elem(&ww_cfg, &zero);
}

/* Job cgroup id of the current task, or 0 when it is not inside a Slurm job. */
static __always_inline __u64 job_cgid(const struct ww_cfg *cfg)
{
	if (!cfg || !cfg->scope_cgid)
		return 0;
	if (bpf_get_current_ancestor_cgroup_id(cfg->scope_level) != cfg->scope_cgid)
		return 0;
	return bpf_get_current_ancestor_cgroup_id(cfg->scope_level + 1);
}

/* Superblock magic of a regular file on a counted filesystem, else 0. */
static __always_inline __u64 file_magic(const struct ww_cfg *cfg, struct file *file)
{
	struct inode *inode = BPF_CORE_READ(file, f_inode);
	__u64 magic;

	if (!inode)
		return 0;
	if ((BPF_CORE_READ(inode, i_mode) & S_IFMT) != S_IFREG)
		return 0;
	magic = BPF_CORE_READ(inode, i_sb, s_magic);
	if (cfg->all_fs)
		return magic;
	return bpf_map_lookup_elem(&ww_fs, &magic) ? magic : 0;
}

static __always_inline struct ww_io_val *io_slot(__u64 cgid, __u64 magic)
{
	struct ww_io_key key = { .cgid = cgid, .magic = magic };
	struct ww_io_val zero = {};
	struct ww_io_val *val;

	val = bpf_map_lookup_elem(&ww_io, &key);
	if (val)
		return val;
	bpf_map_update_elem(&ww_io, &key, &zero, BPF_NOEXIST);
	return bpf_map_lookup_elem(&ww_io, &key);
}

SEC("fexit/vfs_read")
int BPF_PROG(ww_vfs_read, struct file *file, char *buf, size_t count, loff_t *pos, ssize_t ret)
{
	struct ww_cfg *cfg = cfg_get();
	__u64 cgid = job_cgid(cfg);
	struct ww_io_val *val;
	__u64 magic;

	if (!cgid || ret <= 0)
		return 0;
	magic = file_magic(cfg, file);
	if (!magic)
		return 0;
	val = io_slot(cgid, magic);
	if (val) {
		val->rbytes += ret;
		val->rcalls += 1;
	}
	return 0;
}

SEC("fexit/vfs_write")
int BPF_PROG(ww_vfs_write, struct file *file, const char *buf, size_t count, loff_t *pos, ssize_t ret)
{
	struct ww_cfg *cfg = cfg_get();
	__u64 cgid = job_cgid(cfg);
	struct ww_wr_val *wr, fresh = {};
	struct ww_io_val *val;
	__u64 magic, before, fkey;

	if (!cgid || ret <= 0)
		return 0;
	magic = file_magic(cfg, file);
	if (!magic)
		return 0;
	val = io_slot(cgid, magic);
	if (val) {
		val->wbytes += ret;
		val->wcalls += 1;
	}

	/* Track bytes written per open file so a close can be judged. */
	if (!cfg->ckpt_min_bytes)
		return 0;
	fkey = (__u64)file;
	wr = bpf_map_lookup_elem(&ww_wr, &fkey);
	if (!wr) {
		fresh.cgid = cgid;
		bpf_map_update_elem(&ww_wr, &fkey, &fresh, BPF_NOEXIST);
		wr = bpf_map_lookup_elem(&ww_wr, &fkey);
		if (!wr)
			return 0;
	}
	before = wr->bytes;
	wr->bytes = before + ret;
	/* Take the file name once, when it first reaches checkpoint size. The
	 * dentry is still pinned here; it may be gone by the time the file is freed. */
	if (before < cfg->ckpt_min_bytes && wr->bytes >= cfg->ckpt_min_bytes) {
		const unsigned char *name = BPF_CORE_READ(file, f_path.dentry, d_name.name);

		bpf_probe_read_kernel_str(wr->name, sizeof(wr->name), name);
	}
	return 0;
}

SEC("fentry/security_file_open")
int BPF_PROG(ww_file_open, struct file *file)
{
	struct ww_cfg *cfg = cfg_get();
	__u64 cgid = job_cgid(cfg);
	struct ww_io_val *val;
	__u64 magic;

	if (!cgid)
		return 0;
	magic = file_magic(cfg, file);
	if (!magic)
		return 0;
	val = io_slot(cgid, magic);
	if (val)
		val->opens += 1;
	return 0;
}

SEC("fentry/vfs_fsync_range")
int BPF_PROG(ww_fsync, struct file *file)
{
	struct ww_cfg *cfg = cfg_get();
	__u64 cgid = job_cgid(cfg);
	struct ww_io_val *val;
	__u64 magic;

	if (!cgid)
		return 0;
	magic = file_magic(cfg, file);
	if (!magic)
		return 0;
	val = io_slot(cgid, magic);
	if (val)
		val->fsyncs += 1;
	return 0;
}

/* Last reference to an open file dropped: if a job wrote a checkpoint-sized
 * amount into it, record that as the job's latest checkpoint. */
SEC("fentry/security_file_free")
int BPF_PROG(ww_file_free, struct file *file)
{
	__u64 fkey = (__u64)file;
	struct ww_cfg *cfg = cfg_get();
	struct ww_ckpt_val *ck, fresh = {};
	struct ww_wr_val *wr;
	__u64 cgid;

	wr = bpf_map_lookup_elem(&ww_wr, &fkey);
	if (!wr)
		return 0;
	if (cfg && cfg->ckpt_min_bytes && wr->bytes >= cfg->ckpt_min_bytes) {
		cgid = wr->cgid;
		ck = bpf_map_lookup_elem(&ww_ckpt, &cgid);
		if (!ck) {
			bpf_map_update_elem(&ww_ckpt, &cgid, &fresh, BPF_NOEXIST);
			ck = bpf_map_lookup_elem(&ww_ckpt, &cgid);
		}
		if (ck) {
			ck->mono_ns = bpf_ktime_get_ns();
			ck->bytes = wr->bytes;
			ck->count += 1;
			__builtin_memcpy(ck->name, wr->name, sizeof(ck->name));
		}
	}
	bpf_map_delete_elem(&ww_wr, &fkey);
	return 0;
}
