// SPDX-License-Identifier: GPL-2.0
/*
 * wwpcache: page cache accounting and dropping for one filesystem, one
 * directory tree or one file.
 *
 * The stock kernel reports page cache as one number for the whole node
 * (/proc/meminfo) and drops it for the whole node (vm.drop_caches). On a
 * compute node that is too coarse: you cannot see which scratch filesystem
 * or which dataset is holding the memory, and you cannot clear one job's
 * leftovers without also throwing away everything else that is cached.
 *
 * Interface: /proc/wwpcache, root only. Open it read-write, write one
 * command, read the answer back from the same descriptor:
 *
 *	stat PATH	totals for the mount, directory tree or file at PATH
 *	top N PATH	the same, plus the N files holding the most cache
 *	drop PATH	drop clean, unmapped page cache under PATH
 *
 * The bin/wwpcache script wraps this.
 *
 * What is walked is the list of in-memory inodes of PATH's superblock, so
 * cost follows the number of cached inodes, not the size of the tree on disk.
 * Only file data in the page cache is counted. Filesystem metadata and
 * anything a filesystem keeps in a cache of its own (the GPFS pagepool, the
 * ZFS ARC) is not.
 */
#define pr_fmt(fmt) KBUILD_MODNAME ": " fmt

#include <linux/module.h>
#include <linux/kernel.h>
#include <linux/fs.h>
#include <linux/proc_fs.h>
#include <linux/namei.h>
#include <linux/dcache.h>
#include <linux/pagemap.h>
#include <linux/slab.h>
#include <linux/mm.h>
#include <linux/sched.h>
#include <linux/sched/signal.h>
#include <linux/uaccess.h>
#include <linux/ktime.h>
#include <linux/mutex.h>
#include <linux/capability.h>
#include <linux/string.h>
#include <linux/limits.h>

#define WW_BATCH	1024	/* inodes looked at before offering to reschedule */
#define WW_TOP_MAX	100
#define WW_HDR_LEN	512
#define WW_LINE_LEN	(PATH_MAX + 64)

enum ww_verb { WW_STAT, WW_TOP, WW_DROP };

struct ww_top {
	struct inode *inode;	/* referenced */
	unsigned long pages;
};

struct ww_walk {
	/* what to do */
	struct dentry *root;	/* only inodes under this directory, or NULL */
	bool drop;
	struct ww_top *top;
	unsigned int ntop;
	unsigned long top_min;	/* smallest entry once the table is full */
	unsigned int top_used;

	/* what was found */
	u64 sb_inodes;
	u64 cached_inodes;
	u64 cached_pages;
	u64 noname_inodes;	/* tree scope: cached but no name to test */
	u64 noname_pages;
	u64 dropped_inodes;
	u64 dropped_pages;
};

struct ww_ctx {			/* one per open file */
	char *buf;
	size_t len;
};

static DEFINE_MUTEX(ww_lock);	/* one walk at a time; also guards ctx->buf */

static void ww_top_add(struct ww_walk *w, struct inode *inode, unsigned long nr)
{
	unsigned int i, slot = 0;
	unsigned long lo = ULONG_MAX;

	if (w->top_used < w->ntop) {
		slot = w->top_used++;
	} else {
		for (i = 0; i < w->ntop; i++) {
			if (w->top[i].pages < lo) {
				lo = w->top[i].pages;
				slot = i;
			}
		}
		if (nr <= lo)
			return;
		iput(w->top[slot].inode);
	}
	ihold(inode);
	w->top[slot].inode = inode;
	w->top[slot].pages = nr;

	if (w->top_used == w->ntop) {
		lo = ULONG_MAX;
		for (i = 0; i < w->ntop; i++)
			lo = min(lo, w->top[i].pages);
		w->top_min = lo;
	}
}

/* Called with a reference on the inode and no spinlock held. */
static void ww_visit(struct ww_walk *w, struct inode *inode)
{
	unsigned long nr = READ_ONCE(inode->i_mapping->nrpages);

	if (!nr)
		return;

	if (w->root) {
		struct dentry *d = d_find_alias(inode);
		bool inside;

		if (!d) {
			/*
			 * Cached data can outlive the last dentry. Without a
			 * name there is no way to tell which tree it is in,
			 * so it is reported and left alone.
			 */
			w->noname_inodes++;
			w->noname_pages += nr;
			return;
		}
		inside = is_subdir(d, w->root);
		dput(d);
		if (!inside)
			return;
		w->cached_inodes++;
		w->cached_pages += nr;
	}

	if (w->drop) {
		unsigned long freed;

		freed = invalidate_mapping_pages(inode->i_mapping, 0, -1);
		if (freed) {
			w->dropped_inodes++;
			w->dropped_pages += freed;
		}
		nr = READ_ONCE(inode->i_mapping->nrpages);
	}

	if (w->top && nr > w->top_min)
		ww_top_add(w, inode, nr);
}

/*
 * Walk every in-memory inode of a superblock. Same pattern as the kernel's
 * own drop_pagecache_sb(): hold a reference on the current inode while the
 * list lock is dropped, so the walk can resume from it.
 */
static int ww_walk_sb(struct super_block *sb, struct ww_walk *w)
{
	struct inode *inode, *prev = NULL;
	unsigned int batch = 0;
	int err = 0;

	spin_lock(&sb->s_inode_list_lock);
	list_for_each_entry(inode, &sb->s_inodes, i_sb_list) {
		unsigned long nr = READ_ONCE(inode->i_mapping->nrpages);
		bool visit;

		w->sb_inodes++;
		if (nr && !w->root) {
			w->cached_inodes++;
			w->cached_pages += nr;
		}
		visit = nr && (w->root || w->drop ||
			       (w->top && nr > w->top_min));
		if (!visit && ++batch < WW_BATCH && !need_resched())
			continue;
		if (!igrab(inode))	/* being freed */
			continue;
		spin_unlock(&sb->s_inode_list_lock);

		batch = 0;
		if (visit)
			ww_visit(w, inode);
		iput(prev);
		prev = inode;

		if (fatal_signal_pending(current)) {
			err = -EINTR;
			goto out;
		}
		cond_resched();
		spin_lock(&sb->s_inode_list_lock);
	}
	spin_unlock(&sb->s_inode_list_lock);
out:
	iput(prev);
	return err;
}

static inline u64 ww_kb(u64 pages)
{
	return pages << (PAGE_SHIFT - 10);
}

static void ww_sort_top(struct ww_walk *w)
{
	unsigned int i, j;

	for (i = 1; i < w->top_used; i++) {
		struct ww_top t = w->top[i];

		for (j = i; j > 0 && w->top[j - 1].pages < t.pages; j--)
			w->top[j] = w->top[j - 1];
		w->top[j] = t;
	}
}

static size_t ww_print_top(struct ww_walk *w, char *buf, size_t len, size_t size)
{
	char *name = kmalloc(PATH_MAX, GFP_KERNEL);
	unsigned int i;

	ww_sort_top(w);
	for (i = 0; i < w->top_used; i++) {
		struct inode *inode = w->top[i].inode;
		struct dentry *d = d_find_alias(inode);
		char *p = NULL;

		if (d && name) {
			p = dentry_path_raw(d, name, PATH_MAX);
			if (IS_ERR(p))
				p = NULL;
		}
		if (p)
			len += scnprintf(buf + len, size - len, "%llu\t%s\n",
					 ww_kb(w->top[i].pages), p);
		else
			len += scnprintf(buf + len, size - len,
					 "%llu\t(inode %lu, no name)\n",
					 ww_kb(w->top[i].pages), inode->i_ino);
		dput(d);
	}
	kfree(name);
	return len;
}

static int ww_run(struct ww_ctx *c, enum ww_verb verb, unsigned int ntop,
		  const char *name)
{
	struct ww_walk w = {};
	struct super_block *sb;
	struct inode *inode;
	struct path path;
	const char *scope;
	size_t size, len;
	ktime_t t0;
	char *buf;
	unsigned int i;
	int err;

	err = kern_path(name, LOOKUP_FOLLOW, &path);
	if (err)
		return err;
	sb = path.dentry->d_sb;
	inode = d_inode(path.dentry);

	size = WW_HDR_LEN + (size_t)ntop * WW_LINE_LEN;
	buf = kvmalloc(size, GFP_KERNEL);
	if (!buf) {
		err = -ENOMEM;
		goto out_path;
	}
	if (ntop) {
		w.top = kcalloc(ntop, sizeof(*w.top), GFP_KERNEL);
		if (!w.top) {
			err = -ENOMEM;
			goto out_buf;
		}
		w.ntop = ntop;
	}
	w.drop = verb == WW_DROP;

	t0 = ktime_get();
	down_read(&sb->s_umount);
	if (S_ISDIR(inode->i_mode)) {
		if (path.dentry == sb->s_root) {
			scope = "mount";
		} else {
			scope = "tree";
			w.root = path.dentry;
		}
		err = ww_walk_sb(sb, &w);
	} else if (S_ISREG(inode->i_mode)) {
		unsigned long nr = READ_ONCE(inode->i_mapping->nrpages);

		scope = "file";
		w.sb_inodes = 1;
		if (nr) {
			w.cached_inodes = 1;
			w.cached_pages = nr;
			ww_visit(&w, inode);
		}
	} else {
		err = -EINVAL;
	}
	up_read(&sb->s_umount);
	if (err)
		goto out_top;

	len = scnprintf(buf, size,
			"scope=%s fstype=%s dev=%s sb_inodes=%llu cached_inodes=%llu cached_kb=%llu noname_inodes=%llu noname_kb=%llu",
			scope, sb->s_type->name, sb->s_id, w.sb_inodes,
			w.cached_inodes, ww_kb(w.cached_pages),
			w.noname_inodes, ww_kb(w.noname_pages));
	if (w.drop)
		len += scnprintf(buf + len, size - len,
				 " dropped_inodes=%llu dropped_kb=%llu left_kb=%llu",
				 w.dropped_inodes, ww_kb(w.dropped_pages),
				 ww_kb(w.cached_pages - min(w.cached_pages, w.dropped_pages)));
	len += scnprintf(buf + len, size - len, " ms=%lld\n",
			 ktime_ms_delta(ktime_get(), t0));
	if (w.top)
		len = ww_print_top(&w, buf, len, size);

	if (w.drop)
		pr_info("dropped %llu kB from %llu files on %s %s (%s scope) for pid %d (%s)\n",
			ww_kb(w.dropped_pages), w.dropped_inodes,
			sb->s_type->name, sb->s_id, scope,
			task_tgid_nr(current), current->comm);

	kvfree(c->buf);
	c->buf = buf;
	c->len = len;
	buf = NULL;
out_top:
	for (i = 0; i < w.top_used; i++)
		iput(w.top[i].inode);
	kfree(w.top);
out_buf:
	kvfree(buf);
out_path:
	path_put(&path);
	return err;
}

static int ww_open(struct inode *inode, struct file *file)
{
	struct ww_ctx *c;

	if (!capable(CAP_SYS_ADMIN))
		return -EPERM;
	c = kzalloc(sizeof(*c), GFP_KERNEL);
	if (!c)
		return -ENOMEM;
	file->private_data = c;
	return 0;
}

static int ww_release(struct inode *inode, struct file *file)
{
	struct ww_ctx *c = file->private_data;

	kvfree(c->buf);
	kfree(c);
	return 0;
}

static ssize_t ww_read(struct file *file, char __user *ubuf, size_t len,
		       loff_t *ppos)
{
	struct ww_ctx *c = file->private_data;
	ssize_t ret;

	if (mutex_lock_killable(&ww_lock))
		return -EINTR;
	ret = simple_read_from_buffer(ubuf, len, ppos, c->buf, c->len);
	mutex_unlock(&ww_lock);
	return ret;
}

static ssize_t ww_write(struct file *file, const char __user *ubuf, size_t len,
			loff_t *ppos)
{
	struct ww_ctx *c = file->private_data;
	unsigned int ntop = 0;
	enum ww_verb verb;
	char *cmd, *p, *word;
	int err;

	if (!len || len > PATH_MAX + 32)
		return -EINVAL;
	cmd = memdup_user_nul(ubuf, len);
	if (IS_ERR(cmd))
		return PTR_ERR(cmd);

	p = strim(cmd);
	word = strsep(&p, " ");
	err = -EINVAL;
	if (!p)
		goto out;
	if (!strcmp(word, "stat")) {
		verb = WW_STAT;
	} else if (!strcmp(word, "drop")) {
		verb = WW_DROP;
	} else if (!strcmp(word, "top")) {
		verb = WW_TOP;
		word = strsep(&p, " ");
		if (!p || kstrtouint(word, 10, &ntop) || !ntop ||
		    ntop > WW_TOP_MAX)
			goto out;
	} else {
		goto out;
	}
	p = skip_spaces(p);
	if (*p != '/')		/* absolute paths only */
		goto out;

	err = mutex_lock_killable(&ww_lock);
	if (err)
		goto out;
	err = ww_run(c, verb, ntop, p);
	mutex_unlock(&ww_lock);
	*ppos = 0;		/* the answer is read from the start */
out:
	kfree(cmd);
	return err ? err : len;
}

static const struct proc_ops ww_proc_ops = {
	.proc_open	= ww_open,
	.proc_read	= ww_read,
	.proc_write	= ww_write,
	.proc_release	= ww_release,
	.proc_lseek	= default_llseek,
};

static int __init ww_init(void)
{
	if (!proc_create("wwpcache", 0600, NULL, &ww_proc_ops))
		return -ENOMEM;
	pr_info("loaded\n");
	return 0;
}

static void __exit ww_exit(void)
{
	remove_proc_entry("wwpcache", NULL);
}

module_init(ww_init);
module_exit(ww_exit);

MODULE_LICENSE("GPL");
MODULE_AUTHOR("Wirewalk LLC");
MODULE_DESCRIPTION("Page cache accounting and dropping per mount, tree or file");
MODULE_VERSION("0.1.0");
