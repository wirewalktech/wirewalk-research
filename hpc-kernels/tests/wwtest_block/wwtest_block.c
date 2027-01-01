// SPDX-License-Identifier: GPL-2.0
/*
 * wwtest_block: test helper, not for production nodes.
 *
 * Writing a number of seconds to /proc/wwtest_block puts the writer into
 * uninterruptible sleep for that long, inside this module. That is what a
 * task stuck in a filesystem or GPU driver looks like to wwhung.
 */
#include <linux/module.h>
#include <linux/proc_fs.h>
#include <linux/delay.h>
#include <linux/uaccess.h>
#include <linux/kernel.h>

static noinline void wwtest_block_here(unsigned int secs)
{
	msleep(secs * 1000);
	barrier();		/* keep this frame: no tail call into msleep */
}

static ssize_t wwtest_write(struct file *file, const char __user *ubuf,
			    size_t len, loff_t *ppos)
{
	unsigned int secs;
	int err;

	err = kstrtouint_from_user(ubuf, len, 10, &secs);
	if (err)
		return err;
	if (secs > 300)
		return -EINVAL;
	wwtest_block_here(secs);
	return len;
}

static const struct proc_ops wwtest_ops = {
	.proc_write = wwtest_write,
};

static int __init wwtest_init(void)
{
	return proc_create("wwtest_block", 0200, NULL, &wwtest_ops) ? 0 : -ENOMEM;
}

static void __exit wwtest_exit(void)
{
	remove_proc_entry("wwtest_block", NULL);
}

module_init(wwtest_init);
module_exit(wwtest_exit);
MODULE_LICENSE("GPL");
MODULE_DESCRIPTION("Test helper for wwhung: sleep uninterruptibly on request");
