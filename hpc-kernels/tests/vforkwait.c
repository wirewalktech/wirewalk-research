// SPDX-License-Identifier: GPL-2.0
/* Test helper: the parent of a vfork() waits in killable uninterruptible
 * sleep until the child exits. Usage: vforkwait SECONDS */
#include <stdlib.h>
#include <unistd.h>

int main(int argc, char **argv)
{
	int secs = argc > 1 ? atoi(argv[1]) : 10;

	if (vfork() == 0) {
		sleep(secs);
		_exit(0);
	}
	return 0;
}
