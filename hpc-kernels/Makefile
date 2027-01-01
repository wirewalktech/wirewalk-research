# Wirewalk HPC kernel modules.
#
#   make                      build against the running kernel
#   make KVER=5.14.0-503.el9  build against another installed kernel
#   sudo make install         modules into /lib/modules, tools into $(SBINDIR)
#   make test-vm              boot a VM per test kernel and exercise everything
#
# Needs the kernel's build tree (kernel-devel / linux-headers) and its compiler.
KVER    ?= $(shell uname -r)
KDIR    ?= /lib/modules/$(KVER)/build
SBINDIR ?= /usr/local/sbin

all:
	$(MAKE) -C $(KDIR) M=$(CURDIR) modules

test-module:
	$(MAKE) -C $(KDIR) M=$(CURDIR)/tests/wwtest_block modules

install: all
	$(MAKE) -C $(KDIR) M=$(CURDIR) modules_install
	depmod -a $(KVER)
	install -D -m 0755 -t $(DESTDIR)$(SBINDIR) bin/wwpcache bin/wwhung

clean:
	$(MAKE) -C $(KDIR) M=$(CURDIR) clean
	$(MAKE) -C $(KDIR) M=$(CURDIR)/tests/wwtest_block clean

test-vm:
	tests/vm-test.sh

.PHONY: all test-module install clean test-vm
