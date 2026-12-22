# Build preempt/lostwork against a configured Slurm source tree of the same
# version your controller runs.
#
#   make SLURM_SRC=/path/to/slurm-25.11.x
#   sudo make install PLUGIN_DIR=$(scontrol show config | awk '/PluginDir/{print $3}')
#
SLURM_SRC ?= ../../../slurm
PLUGIN_DIR ?= /usr/lib64/slurm
CC ?= gcc
CFLAGS ?= -O2 -g -Wall
CPPFLAGS += -DHAVE_CONFIG_H -I$(SLURM_SRC) -I$(SLURM_SRC)/src

preempt_lostwork.so: preempt_lostwork.c
	$(CC) $(CPPFLAGS) $(CFLAGS) -fPIC -shared -o $@ $<

install: preempt_lostwork.so
	install -m 755 preempt_lostwork.so $(PLUGIN_DIR)/

clean:
	rm -f preempt_lostwork.so

.PHONY: install clean
