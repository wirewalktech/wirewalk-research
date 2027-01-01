// SPDX-License-Identifier: GPL-2.0
/*
 * wwhung: which tasks are stuck in uninterruptible sleep right now, for how
 * long, in which job, and inside which driver.
 *
 * When a parallel filesystem, an NFS server or a GPU driver stops answering,
 * the tasks waiting on it sit in state D. The kernel's own hung-task detector
 * reports them only after two minutes, only to the kernel log, skips killable
 * waits (which is how NFS waits), and says nothing about which job they belong
 * to. This module keeps a live table instead.
 *
 * Every interval_ms it looks at every thread. A thread that is in
 * uninterruptible sleep and has not been scheduled since the previous look
 * (same context-switch count) is still in the same sleep. /proc/wwhung lists
 * those that have been there for min_secs or longer, one per line:
 *
 *	TID TGID UID STATE SECS JOB WHERE COMM CGROUP
 *
 * STATE is D (uninterruptible) or K (killable). JOB is the Slurm job id
 * taken from the cgroup v2 path (.../job_<id>/...), or "-". WHERE is the
 * innermost stack frame that belongs to a loadable module, as module:function
 * (nfs:nfs_wait_bit_killable, mmfs26:..., nvidia:...), or kernel:function
 * when no module is on the stack.
 *
 * SECS counts from the first look that found the thread asleep, so it can
 * under-report by up to one interval.
 *
 * A thread that stays blocked for warn_secs is also reported once in the
 * kernel log, with its full stack when log_stack=1.
 *
 * WHERE needs stack_trace_save_tsk(), which some older kernels do not export
 * to modules (RHEL 9's 5.14 among them). Built against such a kernel the
 * column reads "?" and log_stack=1 is the way to see where a task is stuck.
 */
#define pr_fmt(fmt) KBUILD_MODNAME ": " fmt

#include <linux/module.h>
#include <linux/kernel.h>
#include <linux/version.h>
#include <linux/sched.h>
#include <linux/sched/signal.h>
#include <linux/sched/task.h>
#include <linux/sched/task_stack.h>
#include <linux/sched/debug.h>
#include <linux/stacktrace.h>
#include <linux/hashtable.h>
#include <linux/proc_fs.h>
#include <linux/seq_file.h>
#include <linux/workqueue.h>
#include <linux/cgroup.h>
#include <linux/nsproxy.h>
#include <linux/pid.h>
#include <linux/cred.h>
#include <linux/slab.h>
#include <linux/mutex.h>
#include <linux/ktime.h>
#include <linux/kallsyms.h>
#include <linux/string.h>

static unsigned int interval_ms = 5000;
module_param(interval_ms, uint, 0644);
MODULE_PARM_DESC(interval_ms, "Time between looks at the task list (default 5000)");

static unsigned int min_secs = 10;
module_param(min_secs, uint, 0644);
MODULE_PARM_DESC(min_secs, "List tasks blocked at least this long (default 10)");

static unsigned int warn_secs = 60;
module_param(warn_secs, uint, 0644);
MODULE_PARM_DESC(warn_secs, "Log a task once when blocked this long; 0 disables (default 60)");

static unsigned int max_tasks = 8192;
module_param(max_tasks, uint, 0644);
MODULE_PARM_DESC(max_tasks, "Most blocked tasks tracked at once (default 8192)");

static bool log_stack;
module_param(log_stack, bool, 0644);
MODULE_PARM_DESC(log_stack, "Also write the task's full stack to the kernel log at warn_secs (default off)");

static bool kthreads;
module_param(kthreads, bool, 0644);
MODULE_PARM_DESC(kthreads, "Also track kernel threads (default off)");

#define WH_DEPTH	24
#define WH_WHERE_LEN	96
#define WH_CG_LEN	256
#define WH_BREAK	1024	/* threads looked at between RCU breaks */
#define WH_WARN_BURST	5	/* individual log lines per look */

struct wh_ent {
	struct hlist_node node;
	struct pid *pid;	/* referenced; also the hash key */
	unsigned long sw;	/* context switches when first seen asleep */
	u64 since_ns;
	unsigned long gen;
	bool killable;
	bool warned;
};

static DEFINE_HASHTABLE(wh_tbl, 10);
static DEFINE_MUTEX(wh_lock);		/* table, counters */
static unsigned int wh_count;
static unsigned long wh_gen;
static u64 wh_overflow;			/* tasks not tracked: table full */
static struct delayed_work wh_work;

static inline bool wh_blocked(unsigned int state)
{
	return (state & TASK_UNINTERRUPTIBLE) && !(state & TASK_NOLOAD);
}

static struct wh_ent *wh_find(struct pid *pid)
{
	struct wh_ent *e;

	hash_for_each_possible(wh_tbl, e, node, (unsigned long)pid)
		if (e->pid == pid)
			return e;
	return NULL;
}

static void wh_free(struct wh_ent *e)
{
	hash_del(&e->node);
	put_pid(e->pid);
	kfree(e);
	wh_count--;
}

/* Runs under rcu_read_lock() with wh_lock held. */
static void wh_look_at(struct task_struct *t, u64 now)
{
	unsigned int state = READ_ONCE(t->__state);
	struct pid *pid = task_pid(t);
	unsigned long sw;
	struct wh_ent *e;

	if (!wh_blocked(state) || !pid)
		return;
	if ((t->flags & PF_KTHREAD) && !kthreads)
		return;

	sw = t->nvcsw + t->nivcsw;
	e = wh_find(pid);
	if (!e) {
		if (wh_count >= max_tasks) {
			wh_overflow++;
			return;
		}
		e = kzalloc(sizeof(*e), GFP_ATOMIC);
		if (!e)
			return;
		e->pid = get_pid(pid);
		hash_add(wh_tbl, &e->node, (unsigned long)pid);
		wh_count++;
		e->sw = sw - 1;		/* force the "new sleep" path below */
	}
	if (e->sw != sw) {		/* it ran in between: a new sleep */
		e->sw = sw;
		e->since_ns = now;
		e->warned = false;
	}
	e->killable = state & TASK_WAKEKILL;
	e->gen = wh_gen;
}

/* Let RCU through during a long walk; false if the walk cannot continue. */
static bool wh_rcu_break(struct task_struct *g, struct task_struct *t)
{
	bool alive;

	get_task_struct(g);
	get_task_struct(t);
	rcu_read_unlock();
	cond_resched();
	rcu_read_lock();
	alive = pid_alive(g) && pid_alive(t);
	put_task_struct(t);
	put_task_struct(g);
	return alive;
}

#ifdef WH_HAVE_STACK_SAVE_TSK
#define WH_WHERE 1

/* Scheduler and lock primitives: never the interesting frame. */
static bool wh_is_wait_frame(const char *fn)
{
	static const char * const skip[] = {
		"__schedule", "schedule", "io_schedule", "preempt_schedule",
		"__cond_resched", "wait_for_completion", "__wait_for_common",
		"wait_for_common", "__mutex_lock", "mutex_lock", "rwsem_down",
		"down_read", "down_write", "__down", "down", "bit_wait",
		"out_of_line_wait_on_bit", "__wait_on_bit", "wait_on_bit",
		"folio_wait", "__folio_lock", "wait_on_page", "__lock_page",
		"msleep", "usleep_range", "do_wait_for_common", "wait_woken",
		"rt_mutex", "__rt_mutex", "percpu_down", "percpu_rwsem",
	};
	int i;

	for (i = 0; i < ARRAY_SIZE(skip); i++)
		if (!strncmp(fn, skip[i], strlen(skip[i])))
			return true;
	return false;
}

/*
 * Name the place a sleeping task is waiting in. The first frame inside a
 * module wins; failing that, the first kernel frame that is not a generic
 * wait primitive.
 */
static void wh_where(struct task_struct *t, char *where, size_t len)
{
	unsigned long stack[WH_DEPTH];
	char sym[KSYM_SYMBOL_LEN];
	bool have_kernel = false;
	unsigned int n, i;

	strscpy(where, "?", len);
	n = stack_trace_save_tsk(t, stack, WH_DEPTH, 0);
	for (i = 0; i < n; i++) {
		char *mod, *end;

		snprintf(sym, sizeof(sym), "%pS", (void *)stack[i]);
		mod = strchr(sym, '[');
		end = strpbrk(sym, "+ ");
		if (end)
			*end = '\0';
		if (mod) {
			mod++;
			end = strchr(mod, ']');
			if (end)
				*end = '\0';
			snprintf(where, len, "%.32s:%.60s", mod, sym);
			return;
		}
		if (!have_kernel && !wh_is_wait_frame(sym)) {
			snprintf(where, len, "kernel:%.80s", sym);
			have_kernel = true;
		}
	}
}

#else	/* no exported way to walk another task's stack safely */
#define WH_WHERE 0

static void wh_where(struct task_struct *t, char *where, size_t len)
{
	strscpy(where, "?", len);
}
#endif

static void wh_cgroup(struct task_struct *t, char *buf, size_t len)
{
	struct cgroup *cg;
	bool got;

	strscpy(buf, "-", len);
	rcu_read_lock();
	cg = task_dfl_cgroup(t);
	got = cg && cgroup_tryget(cg);
	rcu_read_unlock();
	if (!got)
		return;
	if (cgroup_path_ns(cg, buf, len, current->nsproxy->cgroup_ns) < 0)
		strscpy(buf, "-", len);
	cgroup_put(cg);
}

/* ".../job_1234/..." -> "1234"; "-" when the task is not in a Slurm job. */
static void wh_job(const char *cg, char *job, size_t len)
{
	const char *p = strstr(cg, "/job_");
	size_t n = 0;

	if (p) {
		p += 5;
		while (p[n] >= '0' && p[n] <= '9' && n + 1 < len)
			n++;
	}
	if (n)
		strscpy(job, p, n + 1);
	else
		strscpy(job, "-", len);
}

/*
 * The task behind an entry, if it is still in the sleep that was recorded.
 * Returns a referenced task or NULL.
 */
static struct task_struct *wh_task(struct wh_ent *e)
{
	struct task_struct *t = get_pid_task(e->pid, PIDTYPE_PID);

	if (!t)
		return NULL;
	if (wh_blocked(READ_ONCE(t->__state)) && t->nvcsw + t->nivcsw == e->sw)
		return t;
	put_task_struct(t);
	return NULL;
}

static void wh_warn(u64 now)
{
	char where[WH_WHERE_LEN], cg[WH_CG_LEN], job[24];
	unsigned int logged = 0, more = 0;
	struct wh_ent *e;
	int bkt;

	if (!warn_secs)
		return;
	hash_for_each(wh_tbl, bkt, e, node) {
		u64 secs = div_u64(now - e->since_ns, NSEC_PER_SEC);
		struct task_struct *t;

		if (e->warned || secs < warn_secs)
			continue;
		e->warned = true;
		if (logged >= WH_WARN_BURST) {
			more++;
			continue;
		}
		t = wh_task(e);
		if (!t)
			continue;
		wh_where(t, where, sizeof(where));
		wh_cgroup(t, cg, sizeof(cg));
		wh_job(cg, job, sizeof(job));
		pr_warn("pid %d (%s) job %s blocked %llus in %s\n",
			task_pid_nr(t), t->comm, job, secs, where);
#ifdef WH_HAVE_SCHED_SHOW_TASK
		if (log_stack)
			sched_show_task(t);
#endif
		put_task_struct(t);
		logged++;
	}
	if (more)
		pr_warn("%u more tasks passed %us blocked; see /proc/wwhung\n",
			more, warn_secs);
}

static void wh_scan(struct work_struct *work)
{
	struct task_struct *g, *t;
	struct hlist_node *tmp;
	unsigned int batch = 0;
	struct wh_ent *e;
	u64 now;
	int bkt;

	mutex_lock(&wh_lock);
	now = ktime_get_ns();
	wh_gen++;

	rcu_read_lock();
	for_each_process_thread(g, t) {
		wh_look_at(t, now);
		if (++batch >= WH_BREAK) {
			batch = 0;
			if (!wh_rcu_break(g, t))
				goto unlock;
		}
	}
unlock:
	rcu_read_unlock();

	/* Whatever was not seen asleep this time has woken up or exited. */
	hash_for_each_safe(wh_tbl, bkt, tmp, e, node)
		if (e->gen != wh_gen)
			wh_free(e);

	wh_warn(now);
	mutex_unlock(&wh_lock);

	schedule_delayed_work(&wh_work,
			      msecs_to_jiffies(max(interval_ms, 100U)));
}

static int wh_show(struct seq_file *m, void *v)
{
	char where[WH_WHERE_LEN], cg[WH_CG_LEN], job[24];
	unsigned int shown = 0;
	struct wh_ent *e;
	u64 now;
	int bkt;

	if (mutex_lock_killable(&wh_lock))
		return -EINTR;
	now = ktime_get_ns();
	seq_puts(m, "TID\tTGID\tUID\tSTATE\tSECS\tJOB\tWHERE\tCOMM\tCGROUP\n");
	hash_for_each(wh_tbl, bkt, e, node) {
		u64 secs = div_u64(now - e->since_ns, NSEC_PER_SEC);
		struct task_struct *t;

		if (secs < min_secs)
			continue;
		t = wh_task(e);
		if (!t)
			continue;
		wh_where(t, where, sizeof(where));
		wh_cgroup(t, cg, sizeof(cg));
		wh_job(cg, job, sizeof(job));
		seq_printf(m, "%d\t%d\t%u\t%c\t%llu\t%s\t%s\t%s\t%s\n",
			   task_pid_nr(t), task_tgid_nr(t),
			   from_kuid(&init_user_ns, task_uid(t)),
			   e->killable ? 'K' : 'D', secs, job, where,
			   t->comm, cg);
		put_task_struct(t);
		shown++;
	}
	seq_printf(m, "# shown=%u tracked=%u untracked=%llu interval_ms=%u min_secs=%u where=%d\n",
		   shown, wh_count, wh_overflow, interval_ms, min_secs, WH_WHERE);
	mutex_unlock(&wh_lock);
	return 0;
}

static int __init wh_init(void)
{
	if (!proc_create_single("wwhung", 0400, NULL, wh_show))
		return -ENOMEM;
	INIT_DELAYED_WORK(&wh_work, wh_scan);
	schedule_delayed_work(&wh_work, 0);
	pr_info("loaded: interval %u ms, list after %u s, log after %u s%s\n",
		interval_ms, min_secs, warn_secs,
		WH_WHERE ? "" : "; this kernel cannot name the blocking function (WHERE is \"?\"), set log_stack=1 to get stacks in the kernel log");
	return 0;
}

static void __exit wh_exit(void)
{
	struct hlist_node *tmp;
	struct wh_ent *e;
	int bkt;

	remove_proc_entry("wwhung", NULL);
	cancel_delayed_work_sync(&wh_work);
	hash_for_each_safe(wh_tbl, bkt, tmp, e, node)
		wh_free(e);
}

module_init(wh_init);
module_exit(wh_exit);

MODULE_LICENSE("GPL");
MODULE_AUTHOR("Wirewalk LLC");
MODULE_DESCRIPTION("Live table of tasks blocked in uninterruptible sleep, by job and driver");
MODULE_VERSION("0.1.0");
